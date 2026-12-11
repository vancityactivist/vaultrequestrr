"""JSON REST API (/api/v1) for machine clients — Home Assistant, scripts.

A thin, platform-neutral surface over the same services the Discord bot uses:
search, request submission (with quota pre-checks, anime routing, approval
tracking), quotas, request history, and account linking. Authenticated with
bearer API keys minted on the dashboard's Settings → API page; requests act on
behalf of a platform-scoped identity (e.g. platform="ha", external_id=the Home
Assistant user id) resolved through the normal account-link table.
"""
from __future__ import annotations

import logging
from typing import Any

from aiohttp import web

from .arr import ArrError
from .linking import LinkStatus
from .seerr import (
    ISSUE_OPEN,
    ISSUE_RESOLVED,
    ISSUE_TYPE_LABELS,
    REQUEST_APPROVED,
    REQUEST_DECLINED,
    REQUEST_PENDING,
    STATUS_AVAILABLE,
    STATUS_PARTIALLY_AVAILABLE,
    STATUS_PENDING,
    STATUS_PROCESSING,
    QuotaStatus,
    SearchResult,
    SeerrError,
)
from .store import AccountLink, TrackedIssue, TrackedRequest

logger = logging.getLogger(__name__)

API_VERSION = "v1"


def build_api_app(bot) -> web.Application:  # type: ignore[no-untyped-def]
    api = ApiV1(bot)
    # Error handling is outermost so even auth failures return clean JSON.
    app = web.Application(middlewares=[api.error_middleware, api.auth_middleware])
    app.add_routes(
        [
            web.get("/status", api.status),
            web.get("/search", api.search),
            web.get("/tv/{tmdb_id}/seasons", api.tv_seasons),
            web.post("/requests", api.create_request),
            web.get("/requests", api.list_requests),
            web.get("/quota", api.quota),
            web.get("/links", api.list_links),
            web.post("/links", api.create_link),
            web.delete("/links/{platform}/{external_id}", api.delete_link),
            web.get("/approvals", api.list_approvals),
            web.post("/approvals/{request_id}/approve", api.approve),
            web.post("/approvals/{request_id}/decline", api.decline),
            web.get("/issues", api.list_issues),
            web.post("/issues", api.create_issue),
            web.post("/issues/{issue_id}/regrab", api.regrab_issue),
            web.post("/issues/{issue_id}/resolve", api.resolve_issue),
            web.post("/issues/{issue_id}/reopen", api.reopen_issue),
            web.get("/webhooks", api.list_webhooks),
            web.post("/webhooks", api.create_webhook),
            web.delete("/webhooks/{hook_id}", api.delete_webhook),
        ]
    )
    return app


def _error(status: int, code: str, message: str) -> web.Response:
    return web.json_response({"error": code, "message": message}, status=status)


class ApiError(Exception):
    """A client-facing error with an HTTP status and machine-readable code."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class ApiV1:
    def __init__(self, bot) -> None:  # type: ignore[no-untyped-def]
        self.bot = bot

    # -- middlewares -------------------------------------------------------

    @web.middleware
    async def auth_middleware(self, request: web.Request, handler):
        header = request.headers.get("Authorization", "")
        token = header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else ""
        if not token or await self.bot.store.verify_api_key(token) is None:
            return _error(401, "unauthorized", "A valid API key is required (Authorization: Bearer …).")
        return await handler(request)

    @web.middleware
    async def error_middleware(self, request: web.Request, handler):
        try:
            return await handler(request)
        except ApiError as exc:
            return _error(exc.status, exc.code, str(exc))
        except SeerrError as exc:
            return _error(502, "seerr_error", str(exc))
        except web.HTTPException:
            raise
        except Exception:  # noqa: BLE001 - never leak a traceback to the client
            logger.exception("Unhandled error in API handler %s", request.path)
            return _error(500, "internal_error", "Internal error; check the VaultRequestrr logs.")

    # -- request parsing helpers -------------------------------------------

    async def _json_body(self, request: web.Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - malformed body
            raise ApiError(400, "invalid_json", "Request body must be JSON.")
        if not isinstance(body, dict):
            raise ApiError(400, "invalid_json", "Request body must be a JSON object.")
        return body

    def _identity(self, source: dict[str, Any] | web.Request) -> tuple[str, str]:
        """(platform, external_id) from a JSON body or query string."""
        getter = source.query.get if isinstance(source, web.Request) else source.get
        platform = str(getter("platform") or "").strip()
        external_id = str(getter("external_id") or "").strip()
        if not platform or not external_id:
            raise ApiError(
                400, "missing_identity",
                "Both 'platform' and 'external_id' are required.",
            )
        return platform, external_id

    async def _require_link(self, platform: str, external_id: str) -> AccountLink:
        link = await self.bot.store.get(external_id, platform)
        if link is None:
            raise ApiError(
                404, "not_linked",
                f"No Seerr account is linked for {platform}/{external_id}. "
                "Create a link first (POST /api/v1/links).",
            )
        return link

    # -- endpoints ---------------------------------------------------------

    async def status(self, request: web.Request) -> web.Response:
        try:
            await self.bot.seerr.test_connection()
            seerr = {"connected": True, "version": self.bot.seerr.server_version}
        except SeerrError as exc:
            seerr = {"connected": False, "error": str(exc)}
        return web.json_response(
            {
                "api_version": API_VERSION,
                "discord_ready": self.bot.is_ready(),
                "seerr": seerr,
            }
        )

    async def search(self, request: web.Request) -> web.Response:
        query = request.query.get("query", "").strip()
        media_type = request.query.get("type", "").strip()
        if not query:
            raise ApiError(400, "missing_query", "The 'query' parameter is required.")
        if media_type not in ("movie", "tv"):
            raise ApiError(400, "invalid_type", "The 'type' parameter must be 'movie' or 'tv'.")
        limit = min(int(request.query.get("limit", "20") or 20), 50)
        results = await self.bot.seerr.search(query, media_type, limit=limit)
        return web.json_response({"results": [_search_result_json(r) for r in results]})

    async def tv_seasons(self, request: web.Request) -> web.Response:
        try:
            tmdb_id = int(request.match_info["tmdb_id"])
        except ValueError:
            raise ApiError(400, "invalid_tmdb_id", "tmdb_id must be an integer.")
        details = await self.bot.seerr.get_tv_details(tmdb_id)
        return web.json_response(
            {
                "tmdb_id": details.tmdb_id,
                "title": details.title,
                "seasons": [
                    {
                        "season_number": s.season_number,
                        "name": s.name,
                        "available": s.available,
                        "requested": s.requested,
                    }
                    for s in details.seasons
                ],
            }
        )

    async def create_request(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        media_type = str(body.get("media_type") or "").strip()
        if media_type not in ("movie", "tv"):
            raise ApiError(400, "invalid_type", "'media_type' must be 'movie' or 'tv'.")
        try:
            tmdb_id = int(body.get("tmdb_id"))
        except (TypeError, ValueError):
            raise ApiError(400, "invalid_tmdb_id", "'tmdb_id' must be an integer.")
        seasons = _parse_seasons(body.get("seasons")) if media_type == "tv" else None
        anime = bool(body.get("anime"))

        platform, external_id = self._identity(body)
        link = await self._require_link(platform, external_id)
        user_id = link.seerr_user_id

        # Same quota pre-check as the Discord flow: friendlier than the raw
        # Seerr rejection, but a lookup hiccup never blocks a real request.
        try:
            quota = await self.bot.seerr.get_quota(user_id)
            status = quota.tv if media_type == "tv" else quota.movie
            if not status.unlimited and (status.remaining or 0) <= 0:
                raise ApiError(
                    409, "quota_exceeded",
                    f"The {media_type} request quota for this user is used up.",
                )
        except SeerrError:
            pass

        override = await self.bot.anime_routing(media_type) if anime else None
        created = await self.bot.seerr.create_request(
            media_type,
            tmdb_id,
            user_id=user_id,
            seasons=seasons,
            **(override or {}),
        )

        request_id = (created or {}).get("id")
        title = await self.bot.seerr.get_title(media_type, tmdb_id)
        seasons_str = _seasons_str(seasons)
        if request_id is not None:
            await self.bot.store.add_tracked_request(
                request_id=int(request_id),
                external_id=external_id,
                media_type=media_type,
                tmdb_id=tmdb_id,
                title=title,
                seasons=seasons_str,
                platform=platform,
                source="api",
            )

        pending = (created or {}).get("status") == REQUEST_PENDING
        if pending and request_id is not None:
            await self.bot.notifications.notify_pending_approval(
                int(request_id),
                media_type=media_type,
                tmdb_id=tmdb_id,
                title=title,
                requester_label=link.plex_username or link.email or external_id,
                seasons=seasons_str,
            )

        return web.json_response(
            {
                "request_id": request_id,
                "title": title,
                "media_type": media_type,
                "tmdb_id": tmdb_id,
                "seasons": seasons_str,
                "anime_routed": override is not None,
                "pending_approval": pending,
            },
            status=201,
        )

    async def list_requests(self, request: web.Request) -> web.Response:
        platform, external_id = self._identity(request)
        limit = min(int(request.query.get("limit", "25") or 25), 100)
        tracked = await self.bot.store.list_tracked_for(external_id, limit, platform)
        return web.json_response({"requests": [_tracked_json(t) for t in tracked]})

    async def quota(self, request: web.Request) -> web.Response:
        platform, external_id = self._identity(request)
        link = await self._require_link(platform, external_id)
        quota = await self.bot.seerr.get_quota(link.seerr_user_id)
        return web.json_response(
            {
                "seerr_user_id": link.seerr_user_id,
                "movie": _quota_json(quota.movie),
                "tv": _quota_json(quota.tv),
            }
        )

    async def list_links(self, request: web.Request) -> web.Response:
        links = await self.bot.store.list_links()
        return web.json_response({"links": [_link_json(link) for link in links]})

    async def create_link(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        platform, external_id = self._identity(body)
        plex_identity = str(body.get("plex_identity") or "").strip()
        if not plex_identity:
            raise ApiError(400, "missing_plex_identity", "'plex_identity' is required.")
        result = await self.bot.linker.link_by_identity(external_id, plex_identity, platform)
        if result.status is LinkStatus.NOT_FOUND:
            raise ApiError(
                404, "no_matching_user",
                f"No Seerr user matches {plex_identity!r}.",
            )
        if result.status is LinkStatus.ERROR:
            raise ApiError(502, "seerr_error", result.message or "Seerr could not be reached.")
        link = await self.bot.store.get(external_id, platform)
        return web.json_response({"link": _link_json(link)}, status=201)

    async def delete_link(self, request: web.Request) -> web.Response:
        platform = request.match_info["platform"]
        external_id = request.match_info["external_id"]
        await self.bot.linker.unlink(external_id, platform)
        return web.json_response({"ok": True})

    # -- approvals ---------------------------------------------------------

    async def list_approvals(self, request: web.Request) -> web.Response:
        pending = await self.bot.seerr.list_pending_requests()
        items = []
        for req in pending:
            tracked = await self.bot.store.get_tracked(req.id)
            title = tracked.title if tracked and tracked.title else None
            if title is None and req.media_type and req.tmdb_id is not None:
                try:
                    title = await self.bot.seerr.get_title(req.media_type, req.tmdb_id)
                except SeerrError:
                    title = None
            items.append(
                {
                    "request_id": req.id,
                    "media_type": req.media_type,
                    "tmdb_id": req.tmdb_id,
                    "title": title,
                    "seasons": req.seasons,
                    "requested_by": req.requested_by_name,
                    "requester": (
                        {"platform": tracked.platform, "external_id": tracked.external_id}
                        if tracked is not None
                        else None
                    ),
                    "created_at": req.created_at,
                }
            )
        return web.json_response({"approvals": items})

    async def approve(self, request: web.Request) -> web.Response:
        return await self._decide(request, approve=True)

    async def decline(self, request: web.Request) -> web.Response:
        return await self._decide(request, approve=False)

    async def _decide(self, request: web.Request, *, approve: bool) -> web.Response:
        from .approvals import dm_requester_decision
        from .events import dispatch_request_decision

        request_id = _int_match(request, "request_id")
        if approve:
            await self.bot.seerr.approve_request(request_id)
        else:
            await self.bot.seerr.decline_request(request_id)
        # Same bookkeeping as the dashboard: reflect the decision locally and
        # suppress the poller's duplicate "declined" DM.
        await self.bot.store.mark_tracked(
            request_id,
            request_status=REQUEST_APPROVED if approve else REQUEST_DECLINED,
            notified_declined=None if approve else True,
        )
        await dispatch_request_decision(self.bot, request_id, approved=approve)
        tracked = await self.bot.store.get_tracked(request_id)
        if tracked is not None:
            await dm_requester_decision(self.bot, tracked, approved=approve)
        return web.json_response({"request_id": request_id, "approved": approve})

    # -- issues ------------------------------------------------------------

    async def list_issues(self, request: web.Request) -> web.Response:
        items = await self.bot.store.recent_issues(100)
        # Overlay live Seerr status so resolutions made elsewhere show through
        # (best-effort, same as the dashboard).
        live: dict[int, int | None] = {}
        try:
            live = {i.id: i.status for i in await self.bot.seerr.list_issues()}
        except SeerrError as exc:
            logger.debug("Could not load live issue statuses: %s", exc)
        return web.json_response(
            {"issues": [_issue_json(it, live.get(it.issue_id, it.status)) for it in items]}
        )

    async def create_issue(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        media_type = str(body.get("media_type") or "").strip()
        if media_type not in ("movie", "tv"):
            raise ApiError(400, "invalid_type", "'media_type' must be 'movie' or 'tv'.")
        try:
            tmdb_id = int(body.get("tmdb_id"))
        except (TypeError, ValueError):
            raise ApiError(400, "invalid_tmdb_id", "'tmdb_id' must be an integer.")
        issue_type = _parse_issue_type(body.get("issue_type"))
        detail = str(body.get("message") or "").strip()
        if not detail:
            raise ApiError(400, "missing_message", "'message' is required.")
        season = _optional_int(body.get("season"), "season")
        episode = _optional_int(body.get("episode"), "episode")
        platform, external_id = self._identity(body)
        link = await self._require_link(platform, external_id)

        media_id = await self.bot.seerr.get_media_id(media_type, tmdb_id)
        if media_id is None:
            raise ApiError(
                409, "not_in_library",
                "Issues can only be filed against media that is in the library.",
            )

        title = await self.bot.seerr.get_title(media_type, tmdb_id)
        reporter = link.plex_username or link.email or external_id
        where = f" (S{season:02d}E{episode:02d})" if season is not None and episode is not None else ""

        # Same attribution flow as the Discord cog: Seerr 3.4+ files the issue
        # under the reporter's own account; otherwise (or when a stale link
        # 403/404s) it lands under the API key's owner with the reporter named
        # in the message text.
        attribute_to = (
            link.seerr_user_id if self.bot.seerr.supports_issue_attribution else None
        )
        unattributed_message = (
            f"Reported by {reporter} ({platform} {external_id}) via VaultRequestrr{where}:\n\n{detail}"
        )
        message = (
            f"{detail}\n\n— via VaultRequestrr{where}"
            if attribute_to is not None
            else unattributed_message
        )
        try:
            created = await self.bot.seerr.create_issue(
                media_id, issue_type, message,
                user_id=attribute_to,
                problem_season=season, problem_episode=episode,
            )
        except SeerrError as exc:
            if attribute_to is None or exc.status not in (403, 404):
                raise
            if exc.status == 403:
                self.bot.seerr.mark_issue_attribution_unsupported()
            logger.warning(
                "Issue attribution failed for Seerr user %s (%s); refiling unattributed",
                attribute_to, exc,
            )
            created = await self.bot.seerr.create_issue(
                media_id, issue_type, unattributed_message,
                problem_season=season, problem_episode=episode,
            )

        issue_id = (created or {}).get("id")
        if issue_id is not None:
            await self.bot.store.add_tracked_issue(
                issue_id=int(issue_id),
                external_id=external_id,
                media_type=media_type,
                tmdb_id=tmdb_id,
                title=title,
                issue_type=issue_type,
                message=detail,
                status=ISSUE_OPEN,
                problem_season=season,
                problem_episode=episode,
                platform=platform,
            )
            await self.bot.notifications.notify_issue_filed(
                int(issue_id),
                media_type=media_type,
                tmdb_id=tmdb_id,
                title=title,
                issue_type=issue_type,
                reporter_label=reporter,
                season=season,
                episode=episode,
                message=detail,
            )
        return web.json_response(
            {"issue_id": issue_id, "title": title, "issue_type": issue_type},
            status=201,
        )

    async def regrab_issue(self, request: web.Request) -> web.Response:
        from datetime import datetime, timezone

        from .issue_actions import _regrab_in_flight

        issue_id = _int_match(request, "issue_id")
        tracked = await self.bot.store.get_tracked_issue(issue_id)
        if tracked is None or tracked.tmdb_id is None or not tracked.media_type:
            raise ApiError(404, "unknown_issue", "This issue can't be re-searched.")
        if tracked.status == ISSUE_RESOLVED:
            raise ApiError(409, "already_resolved", "The issue is already resolved.")
        if _regrab_in_flight(tracked):
            raise ApiError(
                409, "regrab_in_flight",
                "A re-grab is already in flight — waiting for it to import.",
            )
        try:
            result = await self.bot.arr.research(
                tracked.media_type,
                tracked.tmdb_id,
                season=tracked.problem_season,
                episode=tracked.problem_episode,
            )
        except ArrError as exc:
            raise ApiError(502, "arr_error", str(exc))
        if result.grabbed:
            await self.bot.store.mark_issue(
                issue_id,
                regrab_state="grabbed",
                regrab_release=result.release or "",
                regrab_by="API",
                regrab_at=datetime.now(timezone.utc).isoformat(),
            )
        return web.json_response(
            {"issue_id": issue_id, "grabbed": result.grabbed,
             "release": result.release, "message": result.message}
        )

    async def resolve_issue(self, request: web.Request) -> web.Response:
        return await self._set_issue_status(request, resolved=True)

    async def reopen_issue(self, request: web.Request) -> web.Response:
        return await self._set_issue_status(request, resolved=False)

    async def _set_issue_status(self, request: web.Request, *, resolved: bool) -> web.Response:
        issue_id = _int_match(request, "issue_id")
        await self.bot.seerr.update_issue_status(issue_id, resolved=resolved)
        await self.bot.store.mark_issue(
            issue_id, status=ISSUE_RESOLVED if resolved else ISSUE_OPEN
        )
        if resolved:
            # Strip the live Re-grab/Resolve buttons from every Discord card.
            from .issue_actions import sync_issue_cards

            await sync_issue_cards(self.bot, issue_id, "✅ Resolved via the API.")
            await self.bot.store.delete_issue_messages(issue_id)
        return web.json_response({"issue_id": issue_id, "resolved": resolved})

    # -- outbound webhooks -------------------------------------------------

    async def list_webhooks(self, request: web.Request) -> web.Response:
        hooks = await self.bot.store.list_outbound_webhooks()
        return web.json_response(
            {
                "webhooks": [
                    {"id": h.id, "url": h.url, "created_at": h.created_at}
                    for h in hooks
                ]
            }
        )

    async def create_webhook(self, request: web.Request) -> web.Response:
        body = await self._json_body(request)
        url = str(body.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            raise ApiError(400, "invalid_url", "'url' must be an http(s) URL.")
        hook = await self.bot.store.add_outbound_webhook(url)
        # The secret signs every delivery (X-VaultRequestrr-Signature) and is
        # only returned here, once — the subscriber stores it to verify events.
        return web.json_response(
            {"id": hook.id, "url": hook.url, "secret": hook.secret,
             "created_at": hook.created_at},
            status=201,
        )

    async def delete_webhook(self, request: web.Request) -> web.Response:
        await self.bot.store.remove_outbound_webhook(request.match_info["hook_id"])
        return web.json_response({"ok": True})


# -- serialization -----------------------------------------------------------

# The same at-a-glance availability the Discord picker shows as ✅ / 🟡 / ⏳ / 🕒.
_AVAILABILITY = {
    STATUS_AVAILABLE: "available",
    STATUS_PARTIALLY_AVAILABLE: "partially_available",
    STATUS_PROCESSING: "processing",
    STATUS_PENDING: "pending",
}


def _search_result_json(result: SearchResult) -> dict[str, Any]:
    return {
        "media_type": result.media_type,
        "tmdb_id": result.tmdb_id,
        "title": result.title,
        "year": result.year,
        "overview": result.overview,
        "poster_url": result.poster_url,
        "availability": _AVAILABILITY.get(result.status or 0, "not_requested"),
        "in_library": result.in_library,
    }


def _tracked_json(tracked: TrackedRequest) -> dict[str, Any]:
    if tracked.notified_available or tracked.media_status == STATUS_AVAILABLE:
        status = "available"
    elif tracked.notified_declined or tracked.request_status == REQUEST_DECLINED:
        status = "declined"
    else:
        status = "pending"
    return {
        "request_id": tracked.request_id,
        "media_type": tracked.media_type,
        "tmdb_id": tracked.tmdb_id,
        "title": tracked.title,
        "seasons": tracked.seasons,
        "status": status,
        "source": tracked.source,
        "created_at": tracked.created_at,
    }


def _quota_json(status: QuotaStatus) -> dict[str, Any]:
    return {
        "limit": status.limit,
        "used": status.used,
        "remaining": status.remaining,
        "unlimited": status.unlimited,
        "days": status.days,
        "reset_at": status.reset_at.isoformat() if status.reset_at else None,
    }


def _link_json(link: AccountLink) -> dict[str, Any]:
    return {
        "platform": link.platform,
        "external_id": link.external_id,
        "seerr_user_id": link.seerr_user_id,
        "plex_username": link.plex_username,
        "email": link.email,
        "linked_at": link.linked_at,
    }


def _issue_json(issue: TrackedIssue, status: int | None) -> dict[str, Any]:
    return {
        "issue_id": issue.issue_id,
        "media_type": issue.media_type,
        "tmdb_id": issue.tmdb_id,
        "title": issue.title,
        "issue_type": issue.issue_type,
        "issue_type_label": ISSUE_TYPE_LABELS.get(issue.issue_type or 0),
        "message": issue.message,
        "status": "resolved" if status == ISSUE_RESOLVED else "open",
        "season": issue.problem_season,
        "episode": issue.problem_episode,
        "regrab_state": issue.regrab_state,
        "reporter": {"platform": issue.platform, "external_id": issue.external_id},
        "created_at": issue.created_at,
    }


# Accepted spellings for the issue_type field, alongside the raw ISSUE_* codes.
_ISSUE_TYPE_NAMES = {"video": 1, "audio": 2, "subtitle": 3, "subtitles": 3, "other": 4}


def _parse_issue_type(raw: Any) -> int:
    if isinstance(raw, int) and raw in ISSUE_TYPE_LABELS:
        return raw
    if isinstance(raw, str) and raw.strip().lower() in _ISSUE_TYPE_NAMES:
        return _ISSUE_TYPE_NAMES[raw.strip().lower()]
    raise ApiError(
        400, "invalid_issue_type",
        "'issue_type' must be video, audio, subtitle, or other (or the numeric code).",
    )


def _optional_int(raw: Any, name: str) -> int | None:
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ApiError(400, f"invalid_{name}", f"'{name}' must be an integer.")


def _int_match(request: web.Request, name: str) -> int:
    try:
        return int(request.match_info[name])
    except ValueError:
        raise ApiError(400, f"invalid_{name}", f"{name} must be an integer.")


def _parse_seasons(raw: Any) -> list[int] | str | None:
    """Seasons from the request body: a list of ints, 'all', or None."""
    if raw is None or raw == "all":
        return "all" if raw == "all" else None
    if isinstance(raw, list) and all(isinstance(n, int) for n in raw) and raw:
        return raw
    raise ApiError(
        400, "invalid_seasons",
        "'seasons' must be a non-empty list of season numbers or 'all'.",
    )


def _seasons_str(seasons: list[int] | str | None) -> str | None:
    if seasons is None:
        return None
    if isinstance(seasons, str):
        return seasons
    return ",".join(str(n) for n in seasons)
