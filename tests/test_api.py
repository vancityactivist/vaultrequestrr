"""Tests for the /api/v1 JSON API (bearer auth, requests, quotas, links)."""
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from vaultrequestrr.api import build_api_app
from vaultrequestrr.linking import AccountLinker
from vaultrequestrr.seerr import (
    REQUEST_PENDING,
    QuotaStatus,
    SearchResult,
    SeasonInfo,
    SeerrUser,
    TvDetails,
    UserQuota,
)
from vaultrequestrr.store import LinkStore


def _quota(remaining):
    unlimited = remaining is None
    return QuotaStatus(
        limit=0 if unlimited else 5,
        used=0 if unlimited else 5 - remaining,
        remaining=remaining,
        restricted=(not unlimited and remaining <= 0),
        days=7,
    )


class FakeSeerr:
    def __init__(self):
        self.server_version = "3.4.0"
        self.created = []
        self.request_status = REQUEST_PENDING
        self.movie_remaining = None  # None = unlimited
        self.pending = []
        self.approved = []
        self.declined = []
        self.supports_issue_attribution = True
        self.media_id = 110
        self.issues_created = []
        self.issue_attribution_error = None  # SeerrError to raise on attributed filing
        self.live_issues = []
        self.status_updates = []

    async def list_pending_requests(self, *, take=100):
        return self.pending

    async def approve_request(self, request_id):
        self.approved.append(request_id)

    async def decline_request(self, request_id):
        self.declined.append(request_id)

    async def get_media_id(self, media_type, tmdb_id):
        return self.media_id

    async def create_issue(self, media_id, issue_type, message, *,
                           user_id=None, problem_season=None, problem_episode=None):
        if user_id is not None and self.issue_attribution_error is not None:
            exc, self.issue_attribution_error = self.issue_attribution_error, None
            raise exc
        self.issues_created.append(
            {"media_id": media_id, "issue_type": issue_type, "message": message,
             "user_id": user_id, "season": problem_season, "episode": problem_episode}
        )
        return {"id": 55}

    def mark_issue_attribution_unsupported(self):
        self.supports_issue_attribution = False

    async def list_issues(self, *, take=100):
        return self.live_issues

    async def update_issue_status(self, issue_id, *, resolved):
        self.status_updates.append((issue_id, resolved))

    async def test_connection(self):
        return None

    async def search(self, query, media_type, *, max_pages=3, limit=50):
        return [
            SearchResult(
                media_type=media_type, tmdb_id=603, title="The Matrix", year="1999",
                overview="…", poster_url=None, status=5, media_id=1,
            )
        ]

    async def get_tv_details(self, tmdb_id):
        return TvDetails(
            tmdb_id=tmdb_id, title="Severance",
            seasons=[SeasonInfo(1, "Season 1", available=True), SeasonInfo(2, "Season 2")],
        )

    async def get_quota(self, user_id):
        return UserQuota(movie=_quota(self.movie_remaining), tv=_quota(None))

    async def create_request(self, media_type, tmdb_id, *, user_id=None, seasons=None, **kw):
        self.created.append(
            {"media_type": media_type, "tmdb_id": tmdb_id, "user_id": user_id,
             "seasons": seasons, **kw}
        )
        return {"id": 77, "status": self.request_status}

    async def get_title(self, media_type, tmdb_id):
        return f"Title {tmdb_id}"

    async def find_user_by_plex_identity(self, identity):
        if identity == "alice":
            return SeerrUser(7, "Alice", "alice", "alice", "a@e.com")
        return None

    async def add_discord_id(self, user_id, discord_id):
        return None


class FakeNotifications:
    def __init__(self):
        self.pending = []
        self.issues = []

    async def notify_pending_approval(self, request_id, **kwargs):
        self.pending.append((request_id, kwargs))

    async def notify_issue_filed(self, issue_id, **kwargs):
        self.issues.append((issue_id, kwargs))


class FakeArr:
    def __init__(self):
        self.grabbed = True
        self.calls = []

    async def research(self, media_type, tmdb_id, *, season=None, episode=None):
        from vaultrequestrr.arr import ResearchResult

        self.calls.append((media_type, tmdb_id, season, episode))
        return ResearchResult(
            grabbed=self.grabbed,
            message="Grabbed a replacement." if self.grabbed else "No release found.",
            release="Some.Release" if self.grabbed else None,
        )


class RecordingEvents:
    """Stands in for EventDispatcher; records dispatched events for assertions."""

    def __init__(self):
        self.dispatched = []

    async def dispatch(self, event, data):
        self.dispatched.append((event, data))


class FakeBot:
    def __init__(self, store):
        self.store = store
        self.events = RecordingEvents()
        self.seerr = FakeSeerr()
        self.linker = AccountLinker(self.seerr, store)
        self.notifications = FakeNotifications()
        self.arr = FakeArr()
        self.anime_override = None
        self.config = SimpleNamespace(default_seerr_user_id=None)

    async def anime_routing(self, media_type):
        return self.anime_override

    def is_ready(self):
        return True


@pytest.fixture
async def api(tmp_path):
    store = LinkStore(str(tmp_path / "links.sqlite3"))
    await store.connect()
    bot = FakeBot(store)
    _, token = await store.create_api_key("test")
    server = TestServer(build_api_app(bot))
    cli = TestClient(server, headers={"Authorization": f"Bearer {token}"})
    await cli.start_server()
    try:
        yield cli, bot, store
    finally:
        await cli.close()
        await store.close()


@pytest.mark.asyncio
async def test_requires_bearer_token(api):
    cli, _bot, _store = api
    resp = await cli.get("/status", headers={"Authorization": ""})
    assert resp.status == 401
    assert (await resp.json())["error"] == "unauthorized"
    resp = await cli.get("/status", headers={"Authorization": "Bearer vrk_bogus"})
    assert resp.status == 401


@pytest.mark.asyncio
async def test_status(api):
    cli, _bot, _store = api
    resp = await cli.get("/status")
    assert resp.status == 200
    body = await resp.json()
    assert body["seerr"] == {"connected": True, "version": "3.4.0"}
    assert body["discord_ready"] is True


@pytest.mark.asyncio
async def test_search_returns_availability(api):
    cli, _bot, _store = api
    resp = await cli.get("/search", params={"query": "matrix", "type": "movie"})
    assert resp.status == 200
    results = (await resp.json())["results"]
    assert results[0]["title"] == "The Matrix"
    assert results[0]["availability"] == "available"
    assert results[0]["in_library"] is True

    assert (await cli.get("/search", params={"query": "x", "type": "music"})).status == 400
    assert (await cli.get("/search", params={"type": "movie"})).status == 400


@pytest.mark.asyncio
async def test_tv_seasons(api):
    cli, _bot, _store = api
    resp = await cli.get("/tv/95396/seasons")
    body = await resp.json()
    assert body["title"] == "Severance"
    assert body["seasons"][0] == {
        "season_number": 1, "name": "Season 1", "available": True, "requested": False,
    }


@pytest.mark.asyncio
async def test_create_request_attributes_to_linked_user(api):
    cli, bot, store = api
    await store.save("ha-user-1", 7, "alice", "a@e.com", platform="ha")

    resp = await cli.post(
        "/requests",
        json={"media_type": "tv", "tmdb_id": 95396, "seasons": [1],
              "platform": "ha", "external_id": "ha-user-1"},
    )
    assert resp.status == 201
    body = await resp.json()
    assert body["request_id"] == 77 and body["pending_approval"] is True

    assert bot.seerr.created[0]["user_id"] == 7
    assert bot.seerr.created[0]["seasons"] == [1]

    tracked = await store.get_tracked(77)
    assert tracked.platform == "ha" and tracked.external_id == "ha-user-1"
    assert tracked.source == "api" and tracked.seasons == "1"

    # Pending requests still ping the Discord admins.
    assert bot.notifications.pending[0][0] == 77
    assert bot.notifications.pending[0][1]["requester_label"] == "alice"


@pytest.mark.asyncio
async def test_create_request_requires_link(api):
    cli, _bot, _store = api
    resp = await cli.post(
        "/requests",
        json={"media_type": "movie", "tmdb_id": 603,
              "platform": "ha", "external_id": "nobody"},
    )
    assert resp.status == 404
    assert (await resp.json())["error"] == "not_linked"


@pytest.mark.asyncio
async def test_create_request_quota_exceeded(api):
    cli, bot, store = api
    await store.save("u", 7, "alice", "a@e.com", platform="ha")
    bot.seerr.movie_remaining = 0
    resp = await cli.post(
        "/requests",
        json={"media_type": "movie", "tmdb_id": 603, "platform": "ha", "external_id": "u"},
    )
    assert resp.status == 409
    assert (await resp.json())["error"] == "quota_exceeded"
    assert bot.seerr.created == []


@pytest.mark.asyncio
async def test_create_request_anime_routing(api):
    cli, bot, store = api
    await store.save("u", 7, "alice", "a@e.com", platform="ha")
    bot.anime_override = {"server_id": 2}
    resp = await cli.post(
        "/requests",
        json={"media_type": "tv", "tmdb_id": 1, "seasons": "all", "anime": True,
              "platform": "ha", "external_id": "u"},
    )
    assert (await resp.json())["anime_routed"] is True
    assert bot.seerr.created[0]["server_id"] == 2


@pytest.mark.asyncio
async def test_list_requests_and_quota(api):
    cli, _bot, store = api
    await store.save("u", 7, "alice", "a@e.com", platform="ha")
    await store.add_tracked_request(1, "u", "movie", 603, "The Matrix", None, platform="ha")

    resp = await cli.get("/requests", params={"platform": "ha", "external_id": "u"})
    reqs = (await resp.json())["requests"]
    assert len(reqs) == 1 and reqs[0]["title"] == "The Matrix"
    assert reqs[0]["status"] == "pending"

    resp = await cli.get("/quota", params={"platform": "ha", "external_id": "u"})
    body = await resp.json()
    assert body["seerr_user_id"] == 7
    assert body["movie"]["unlimited"] is True


@pytest.mark.asyncio
async def test_link_lifecycle(api):
    cli, _bot, store = api
    resp = await cli.post(
        "/links",
        json={"platform": "ha", "external_id": "ha-1", "plex_identity": "alice"},
    )
    assert resp.status == 201
    assert (await resp.json())["link"]["seerr_user_id"] == 7

    resp = await cli.get("/links")
    assert len((await resp.json())["links"]) == 1

    resp = await cli.post(
        "/links",
        json={"platform": "ha", "external_id": "ha-2", "plex_identity": "nobody"},
    )
    assert resp.status == 404
    assert (await resp.json())["error"] == "no_matching_user"

    resp = await cli.delete("/links/ha/ha-1")
    assert resp.status == 200
    assert await store.get("ha-1", "ha") is None


# -- approvals ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_approvals_resolves_titles_and_identity(api):
    from vaultrequestrr.seerr import PendingRequest

    cli, bot, store = api
    await store.add_tracked_request(9, "ha-1", "tv", 95396, "Severance", "1", platform="ha")
    bot.seerr.pending = [
        PendingRequest(id=9, media_type="tv", tmdb_id=95396, requested_by_id=7,
                       requested_by_name="alice", seasons=[1], created_at="t"),
        PendingRequest(id=10, media_type="movie", tmdb_id=603, requested_by_id=8,
                       requested_by_name="bob", seasons=[], created_at="t"),
    ]

    items = (await (await cli.get("/approvals")).json())["approvals"]
    assert items[0]["title"] == "Severance"  # from the tracked row
    assert items[0]["requester"] == {"platform": "ha", "external_id": "ha-1"}
    assert items[1]["title"] == "Title 603"  # untracked: resolved via Seerr
    assert items[1]["requester"] is None


@pytest.mark.asyncio
async def test_approve_marks_tracked_and_dispatches_event(api):
    cli, bot, store = api
    await store.add_tracked_request(9, "ha-1", "movie", 603, "The Matrix", None, platform="ha")

    resp = await cli.post("/approvals/9/approve")
    assert resp.status == 200
    assert bot.seerr.approved == [9]
    assert (await store.get_tracked(9)).request_status == 2  # REQUEST_APPROVED
    assert bot.events.dispatched[0][0] == "request_approved"
    assert bot.events.dispatched[0][1]["requester"]["external_id"] == "ha-1"


@pytest.mark.asyncio
async def test_decline_suppresses_poller_dm(api):
    cli, bot, store = api
    await store.add_tracked_request(9, "ha-1", "movie", 603, "The Matrix", None, platform="ha")

    resp = await cli.post("/approvals/9/decline")
    assert resp.status == 200
    assert bot.seerr.declined == [9]
    tracked = await store.get_tracked(9)
    assert tracked.notified_declined  # the poller won't double-notify
    assert bot.events.dispatched[0][0] == "request_declined"


# -- issues ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_issue_attributed(api):
    cli, bot, store = api
    await store.save("ha-1", 7, "alice", "a@e.com", platform="ha")

    resp = await cli.post(
        "/issues",
        json={"media_type": "tv", "tmdb_id": 95396, "issue_type": "video",
              "message": "macroblocking in S01E02", "season": 1, "episode": 2,
              "platform": "ha", "external_id": "ha-1"},
    )
    assert resp.status == 201
    assert (await resp.json())["issue_id"] == 55

    filed = bot.seerr.issues_created[0]
    assert filed["user_id"] == 7 and filed["media_id"] == 110
    assert filed["season"] == 1 and filed["episode"] == 2
    assert "— via VaultRequestrr" in filed["message"]

    tracked = await store.get_tracked_issue(55)
    assert tracked.platform == "ha" and tracked.external_id == "ha-1"
    assert bot.notifications.issues[0][0] == 55


@pytest.mark.asyncio
async def test_create_issue_falls_back_unattributed_on_stale_link(api):
    from vaultrequestrr.seerr import SeerrError

    cli, bot, store = api
    await store.save("ha-1", 7, "alice", "a@e.com", platform="ha")
    bot.seerr.issue_attribution_error = SeerrError("user gone", status=404)

    resp = await cli.post(
        "/issues",
        json={"media_type": "movie", "tmdb_id": 603, "issue_type": 1,
              "message": "bad audio", "platform": "ha", "external_id": "ha-1"},
    )
    assert resp.status == 201
    filed = bot.seerr.issues_created[0]
    assert filed["user_id"] is None
    assert "Reported by alice (ha ha-1)" in filed["message"]


@pytest.mark.asyncio
async def test_create_issue_requires_library_media(api):
    cli, bot, store = api
    await store.save("ha-1", 7, "alice", "a@e.com", platform="ha")
    bot.seerr.media_id = None

    resp = await cli.post(
        "/issues",
        json={"media_type": "movie", "tmdb_id": 603, "issue_type": "other",
              "message": "x", "platform": "ha", "external_id": "ha-1"},
    )
    assert resp.status == 409
    assert (await resp.json())["error"] == "not_in_library"


@pytest.mark.asyncio
async def test_regrab_marks_in_flight_and_rejects_second_attempt(api):
    cli, bot, store = api
    await store.add_tracked_issue(5, "ha-1", "movie", 603, "The Matrix", 1, "m", 1, platform="ha")

    resp = await cli.post("/issues/5/regrab")
    assert resp.status == 200
    body = await resp.json()
    assert body["grabbed"] is True and body["release"] == "Some.Release"
    tracked = await store.get_tracked_issue(5)
    assert tracked.regrab_state == "grabbed" and tracked.regrab_by == "API"

    resp = await cli.post("/issues/5/regrab")
    assert resp.status == 409
    assert (await resp.json())["error"] == "regrab_in_flight"


@pytest.mark.asyncio
async def test_resolve_and_reopen_issue(api):
    cli, bot, store = api
    await store.add_tracked_issue(5, "ha-1", "movie", 603, "M", 1, "m", 1, platform="ha")

    assert (await cli.post("/issues/5/resolve")).status == 200
    assert bot.seerr.status_updates == [(5, True)]
    assert (await store.get_tracked_issue(5)).status == 2

    assert (await cli.post("/issues/5/reopen")).status == 200
    assert (await store.get_tracked_issue(5)).status == 1

    listed = (await (await cli.get("/issues")).json())["issues"]
    assert listed[0]["status"] == "open"
    assert listed[0]["reporter"] == {"platform": "ha", "external_id": "ha-1"}


# -- webhooks ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_registration_lifecycle(api):
    cli, _bot, store = api
    resp = await cli.post("/webhooks", json={"url": "http://ha.local:8123/api/webhook/abc"})
    assert resp.status == 201
    created = await resp.json()
    assert created["secret"]  # shown once, for signature verification

    listed = (await (await cli.get("/webhooks")).json())["webhooks"]
    assert len(listed) == 1 and "secret" not in listed[0]

    assert (await cli.post("/webhooks", json={"url": "ftp://nope"})).status == 400

    assert (await cli.delete(f"/webhooks/{created['id']}")).status == 200
    assert await store.list_outbound_webhooks() == []
