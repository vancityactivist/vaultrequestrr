"""PlexLinkView: the Discord 'Sign in with Plex' prompt."""
from types import SimpleNamespace

import discord
import pytest

from vaultrequestrr.link_ui import PlexLinkView
from vaultrequestrr.linking import LinkResult, LinkStatus, PlexLinkStart
from vaultrequestrr.seerr import SeerrUser

START = PlexLinkStart(pin_id=7, code="CODE", auth_url="https://app.plex.tv/auth#?code=CODE")
ALICE = SeerrUser(id=1, display_name="Alice", username="alice", plex_username="alice_plex", email=None)


class FakeResponse:
    def __init__(self):
        self.deferred = False
        self.sent = []

    async def defer(self, **_):
        self.deferred = True

    async def send_message(self, content, **_):
        self.sent.append(content)


class FakeInteraction:
    def __init__(self, user_id):
        self.user = SimpleNamespace(id=user_id)
        self.response = FakeResponse()
        self.edits = []

    async def edit_original_response(self, **kwargs):
        self.edits.append(kwargs)


class FakeLinker:
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def complete_plex_link(self, discord_id, start):
        self.calls.append((discord_id, start))
        return self.result


def make_view(result, continued):
    bot = SimpleNamespace(linker=FakeLinker(result), seerr_url="http://seerr")

    async def on_linked(interaction, user):
        continued.append((interaction, user))

    return bot, PlexLinkView(bot, 42, START, on_linked)


@pytest.mark.asyncio
async def test_view_has_plex_sign_in_link():
    _bot, view = make_view(LinkResult(LinkStatus.PENDING), [])
    links = [c for c in view.children if isinstance(c, discord.ui.Button) and c.url]
    assert links and links[0].url == START.auth_url


@pytest.mark.asyncio
async def test_linked_runs_continuation():
    continued = []
    bot, view = make_view(LinkResult(LinkStatus.LINKED, user=ALICE), continued)
    inter = FakeInteraction(42)
    await view.confirm.callback(inter)
    assert bot.linker.calls == [("42", START)]
    assert continued and continued[0][1] is ALICE
    assert "Linked" in inter.edits[0]["content"]


@pytest.mark.asyncio
async def test_pending_keeps_prompt_and_does_not_continue():
    continued = []
    _bot, view = make_view(LinkResult(LinkStatus.PENDING), continued)
    inter = FakeInteraction(42)
    await view.confirm.callback(inter)
    assert not continued
    assert inter.edits[-1]["view"] is view


@pytest.mark.asyncio
async def test_claimed_account_is_refused():
    continued = []
    _bot, view = make_view(LinkResult(LinkStatus.CLAIMED, user=ALICE), continued)
    inter = FakeInteraction(42)
    await view.confirm.callback(inter)
    assert not continued
    assert "already linked" in inter.edits[-1]["content"]
    assert inter.edits[-1]["view"] is None


@pytest.mark.asyncio
async def test_other_user_cannot_press_the_button():
    continued = []
    bot, view = make_view(LinkResult(LinkStatus.LINKED, user=ALICE), continued)
    inter = FakeInteraction(99)
    await view.confirm.callback(inter)
    assert not bot.linker.calls and not continued
    assert inter.response.sent
