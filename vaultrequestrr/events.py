"""Outbound event webhooks: push request/issue lifecycle events to subscribers.

Wherever the notifications pipeline DMs a Discord user, it also hands the event
to this dispatcher, which POSTs a signed JSON payload to every registered
webhook (registered via POST /api/v1/webhooks — typically a Home Assistant
webhook URL). Delivery is fire-and-forget: a dead subscriber is logged and
never blocks or fails the flow that raised the event.

Payload shape:
    {"event": "...", "timestamp": "...", "data": {...}}
with the raw body signed per subscriber as
    X-VaultRequestrr-Signature: sha256=<hex hmac-sha256(secret, body)>

Events: approval_needed, request_approved, request_declined,
request_available, issue_filed, issue_resolved.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from datetime import datetime, timezone
from typing import Any

import httpx

from .store import OutboundWebhook, TrackedRequest

logger = logging.getLogger(__name__)

DELIVERY_TIMEOUT_SECONDS = 10


def sign(secret: str, body: bytes) -> str:
    """The signature header value for a payload body."""
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


class EventDispatcher:
    def __init__(self, bot) -> None:  # type: ignore[no-untyped-def]
        self.bot = bot
        # Keep task references so in-flight deliveries aren't garbage-collected.
        self._tasks: set[asyncio.Task] = set()

    async def dispatch(self, event: str, data: dict[str, Any]) -> None:
        """Queue a delivery of this event to every registered webhook."""
        try:
            hooks = await self.bot.store.list_outbound_webhooks()
        except Exception:  # noqa: BLE001 - events must never break the caller
            logger.exception("Could not load outbound webhooks")
            return
        if not hooks:
            return
        body = json.dumps(
            {
                "event": event,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "data": data,
            }
        ).encode()
        for hook in hooks:
            task = asyncio.create_task(self._deliver(hook, event, body))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _deliver(self, hook: OutboundWebhook, event: str, body: bytes) -> None:
        headers = {
            "Content-Type": "application/json",
            "X-VaultRequestrr-Event": event,
            "X-VaultRequestrr-Signature": sign(hook.secret, body),
        }
        try:
            async with httpx.AsyncClient(timeout=DELIVERY_TIMEOUT_SECONDS) as client:
                response = await client.post(hook.url, content=body, headers=headers)
            if response.status_code >= 400:
                logger.warning(
                    "Webhook %s rejected %s event: HTTP %s",
                    hook.url, event, response.status_code,
                )
        except httpx.HTTPError as exc:
            logger.warning("Webhook %s unreachable for %s event: %s", hook.url, event, exc)

    async def wait_idle(self) -> None:
        """Wait for in-flight deliveries (used by tests and shutdown)."""
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)


def tracked_request_data(tracked: TrackedRequest) -> dict[str, Any]:
    """The common payload fields for events about a tracked request."""
    return {
        "request_id": tracked.request_id,
        "media_type": tracked.media_type,
        "tmdb_id": tracked.tmdb_id,
        "title": tracked.title,
        "seasons": tracked.seasons,
        "requester": {"platform": tracked.platform, "external_id": tracked.external_id},
        "source": tracked.source,
    }


async def dispatch_request_decision(bot, request_id: int, *, approved: bool) -> None:  # type: ignore[no-untyped-def]
    """Emit request_approved/request_declined after an admin decision.

    Shared by every decision surface (Discord buttons, dashboard, API) so the
    event fires no matter where the request was approved or declined.
    """
    tracked = await bot.store.get_tracked(request_id)
    data = (
        tracked_request_data(tracked)
        if tracked is not None
        else {"request_id": request_id}
    )
    await bot.events.dispatch(
        "request_approved" if approved else "request_declined", data
    )
