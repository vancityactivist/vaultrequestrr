import httpx
import pytest

from vaultrequestrr.linking import AccountLinker, LinkStatus
from vaultrequestrr.seerr import SeerrClient
from vaultrequestrr.store import LinkStore

USERS_PAYLOAD = {
    "results": [
        {"id": 1, "displayName": "Alice", "username": "alice", "plexUsername": "alice_plex", "email": "alice@example.com"},
    ]
}


@pytest.fixture
async def store(tmp_path):
    s = LinkStore(str(tmp_path / "links.sqlite3"))
    await s.connect()
    try:
        yield s
    finally:
        await s.close()


def seerr_with(handler) -> SeerrClient:
    return SeerrClient("http://seerr:5055", "key", transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_link_success_saves_and_writes_back(store):
    writeback = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/user":
            return httpx.Response(200, json=USERS_PAYLOAD)
        if path.endswith("/settings/notifications"):
            if request.method == "GET":
                return httpx.Response(200, json={})
            writeback["body"] = request.content
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"message": "nope"})

    seerr = seerr_with(handler)
    linker = AccountLinker(seerr, store)
    try:
        result = await linker.link_by_identity("discord-1", "alice_plex")
    finally:
        await seerr.aclose()

    assert result.status is LinkStatus.LINKED
    assert result.user.id == 1
    assert await linker.is_linked("discord-1")
    link = await store.get("discord-1")
    assert link.seerr_user_id == 1
    assert writeback, "expected a write-back POST to Seerr notification settings"


@pytest.mark.asyncio
async def test_link_not_found(store):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=USERS_PAYLOAD)

    seerr = seerr_with(handler)
    linker = AccountLinker(seerr, store)
    try:
        result = await linker.link_by_identity("discord-2", "does-not-exist")
    finally:
        await seerr.aclose()

    assert result.status is LinkStatus.NOT_FOUND
    assert not await linker.is_linked("discord-2")


@pytest.mark.asyncio
async def test_link_survives_writeback_failure(store):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/user":
            return httpx.Response(200, json=USERS_PAYLOAD)
        # notification settings calls fail
        return httpx.Response(500, json={"message": "boom"})

    seerr = seerr_with(handler)
    linker = AccountLinker(seerr, store)
    try:
        result = await linker.link_by_identity("discord-3", "alice@example.com")
    finally:
        await seerr.aclose()

    # Local link must still succeed even though write-back failed.
    assert result.status is LinkStatus.LINKED
    assert await linker.is_linked("discord-3")


# -- verified Plex sign-in --------------------------------------------------

PLEX_USERS_PAYLOAD = {
    "results": [
        {"id": 1, "displayName": "Alice", "username": "alice", "plexUsername": "alice_plex",
         "email": "alice@example.com", "plexId": 111},
        {"id": 2, "displayName": "Bob", "username": "bob", "plexUsername": "bobby",
         "email": "bob@example.com", "plexId": 222},
    ]
}


class FakePlexAuth:
    """Stands in for PlexAuth: returns a fixed token/account."""

    def __init__(self, token, account):
        self.token = token
        self.account = account
        self.closed = False

    async def create_pin(self, client_id):
        assert client_id == "cid"
        return 7, "CODE", "https://app.plex.tv/auth#?code=CODE"

    async def check_pin(self, pin_id, client_id, code=None):
        assert (pin_id, client_id, code) == (7, "cid", "CODE")
        return self.token

    async def get_account(self, token, client_id):
        assert token == self.token
        return self.account

    async def aclose(self):
        self.closed = True


async def _cid():
    return "cid"


def plex_linker(store, token, account, handler=None):
    def default_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/user":
            return httpx.Response(200, json=PLEX_USERS_PAYLOAD)
        return httpx.Response(200, json={})

    seerr = seerr_with(handler or default_handler)
    linker = AccountLinker(
        seerr, store, plex_client_id=_cid,
        plex_auth_factory=lambda: FakePlexAuth(token, account),
    )
    return seerr, linker


@pytest.mark.asyncio
async def test_plex_link_matches_by_plex_account_id(store):
    from vaultrequestrr.plex import PlexAccount

    # Username/email differ from Seerr's copy, but the Plex id is authoritative.
    seerr, linker = plex_linker(store, "tok", PlexAccount(id=222, username="renamed", email=None))
    try:
        start = await linker.start_plex_link()
        result = await linker.complete_plex_link("discord-9", start)
    finally:
        await seerr.aclose()
    assert result.status is LinkStatus.LINKED
    assert result.user.id == 2
    assert (await store.get("discord-9")).seerr_user_id == 2


@pytest.mark.asyncio
async def test_plex_link_pending_until_signed_in(store):
    from vaultrequestrr.plex import PlexAccount

    seerr, linker = plex_linker(store, None, PlexAccount(id=111, username=None, email=None))
    try:
        start = await linker.start_plex_link()
        result = await linker.complete_plex_link("discord-9", start)
    finally:
        await seerr.aclose()
    assert result.status is LinkStatus.PENDING
    assert not await linker.is_linked("discord-9")


@pytest.mark.asyncio
async def test_plex_link_never_matches_display_name(store):
    from vaultrequestrr.plex import PlexAccount

    # A Plex account whose username equals someone's *display name* must not match.
    seerr, linker = plex_linker(store, "tok", PlexAccount(id=999, username="Alice", email=None))
    try:
        start = await linker.start_plex_link()
        result = await linker.complete_plex_link("discord-9", start)
    finally:
        await seerr.aclose()
    assert result.status is LinkStatus.NOT_FOUND


@pytest.mark.asyncio
async def test_plex_link_refuses_account_claimed_by_someone_else(store):
    from vaultrequestrr.plex import PlexAccount

    await store.save(external_id="owner", seerr_user_id=1, plex_username="alice_plex", email=None)
    seerr, linker = plex_linker(store, "tok", PlexAccount(id=111, username="alice_plex", email=None))
    try:
        start = await linker.start_plex_link()
        result = await linker.complete_plex_link("intruder", start)
        # The rightful owner can re-link to their own account.
        again = await linker.complete_plex_link("owner", start)
    finally:
        await seerr.aclose()
    assert result.status is LinkStatus.CLAIMED
    assert not await linker.is_linked("intruder")
    assert again.status is LinkStatus.LINKED


@pytest.mark.asyncio
async def test_plex_link_allows_same_person_on_another_platform(store):
    from vaultrequestrr.plex import PlexAccount

    # An admin-created Home Assistant link to Alice must not block Alice's Discord sign-in.
    await store.save(external_id="ha-user", seerr_user_id=1, plex_username="alice_plex",
                     email=None, platform="ha")
    seerr, linker = plex_linker(store, "tok", PlexAccount(id=111, username="alice_plex", email=None))
    try:
        start = await linker.start_plex_link()
        result = await linker.complete_plex_link("discord-alice", start)
    finally:
        await seerr.aclose()
    assert result.status is LinkStatus.LINKED
