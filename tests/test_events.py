"""Tests for the outbound event webhook dispatcher."""
import json
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from vaultrequestrr.events import EventDispatcher, dispatch_request_decision, sign
from vaultrequestrr.store import LinkStore


@pytest.fixture
async def store(tmp_path):
    s = LinkStore(str(tmp_path / "links.sqlite3"))
    await s.connect()
    try:
        yield s
    finally:
        await s.close()


@pytest.fixture
async def receiver():
    """A live HTTP endpoint that records every delivery it receives."""
    received = []

    async def handle(request):
        received.append(
            {
                "body": await request.read(),
                "event": request.headers.get("X-VaultRequestrr-Event"),
                "signature": request.headers.get("X-VaultRequestrr-Signature"),
            }
        )
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_post("/hook", handle)
    server = TestServer(app)
    await server.start_server()
    try:
        yield str(server.make_url("/hook")), received
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_delivers_signed_payload(store, receiver):
    url, received = receiver
    hook = await store.add_outbound_webhook(url)
    dispatcher = EventDispatcher(SimpleNamespace(store=store))

    await dispatcher.dispatch("request_available", {"request_id": 10, "title": "The Matrix"})
    await dispatcher.wait_idle()

    assert len(received) == 1
    delivery = received[0]
    assert delivery["event"] == "request_available"
    assert delivery["signature"] == sign(hook.secret, delivery["body"])
    payload = json.loads(delivery["body"])
    assert payload["event"] == "request_available"
    assert payload["data"] == {"request_id": 10, "title": "The Matrix"}
    assert payload["timestamp"]


@pytest.mark.asyncio
async def test_delivers_to_every_webhook(store, receiver):
    url, received = receiver
    await store.add_outbound_webhook(url)
    await store.add_outbound_webhook(url)
    dispatcher = EventDispatcher(SimpleNamespace(store=store))

    await dispatcher.dispatch("issue_filed", {"issue_id": 5})
    await dispatcher.wait_idle()
    assert len(received) == 2


@pytest.mark.asyncio
async def test_unreachable_webhook_never_raises(store):
    await store.add_outbound_webhook("http://127.0.0.1:1/hook")
    dispatcher = EventDispatcher(SimpleNamespace(store=store))
    await dispatcher.dispatch("request_available", {"request_id": 1})
    await dispatcher.wait_idle()  # completes without raising


@pytest.mark.asyncio
async def test_no_webhooks_is_a_noop(store):
    dispatcher = EventDispatcher(SimpleNamespace(store=store))
    await dispatcher.dispatch("request_available", {"request_id": 1})
    await dispatcher.wait_idle()


@pytest.mark.asyncio
async def test_dispatch_request_decision_includes_tracked_data(store):
    await store.add_tracked_request(10, "ha-1", "movie", 603, "The Matrix", None, platform="ha")
    dispatched = []

    class RecordingEvents:
        async def dispatch(self, event, data):
            dispatched.append((event, data))

    bot = SimpleNamespace(store=store, events=RecordingEvents())
    await dispatch_request_decision(bot, 10, approved=True)
    await dispatch_request_decision(bot, 999, approved=False)  # untracked: id only

    assert dispatched[0][0] == "request_approved"
    assert dispatched[0][1]["title"] == "The Matrix"
    assert dispatched[0][1]["requester"] == {"platform": "ha", "external_id": "ha-1"}
    assert dispatched[1] == ("request_declined", {"request_id": 999})
