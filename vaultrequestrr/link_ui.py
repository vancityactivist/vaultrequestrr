"""Discord UI for self-service account linking via "Sign in with Plex".

The user gets an ephemeral message with a link button to Plex's sign-in page
and an "I've signed in" button. Pressing it checks the PIN, reads the verified
Plex account, and links the matching Seerr user. Typing a username is no longer
accepted: that let anyone claim someone else's account.
"""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Awaitable, Callable

import discord

from .linking import LinkStatus, PlexLinkStart
from .plex import PlexError
from .seerr import SeerrUser

if TYPE_CHECKING:  # pragma: no cover
    from .bot import VaultRequestrr

logger = logging.getLogger(__name__)

# Plex PINs stay valid for a while; give the user time to sign in.
LINK_TIMEOUT = 600.0

# Called once the user is linked. The interaction has already been deferred as an
# update of the link message, so use `edit_original_response` / `followup`.
OnLinked = Callable[[discord.Interaction, SeerrUser], Awaitable[None]]

PROMPT = (
    "🔗 **Link your Plex account first.**\n"
    "1. Click **Sign in with Plex** and approve VaultRequestrr.\n"
    "2. Come back and press **I've signed in**.\n"
    "-# VaultRequestrr only reads which Plex account you are; it doesn't keep your Plex login."
)


async def prompt_plex_link(
    bot: "VaultRequestrr", interaction: discord.Interaction, on_linked: OnLinked
) -> None:
    """Answer `interaction` with the Plex sign-in prompt (it must not be responded to yet)."""
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        start = await bot.linker.start_plex_link()
    except PlexError as exc:
        logger.warning("Could not start Plex sign-in: %s", exc)
        await interaction.followup.send(
            f"⚠️ Couldn't reach Plex to start sign-in: {exc}", ephemeral=True
        )
        return
    view = PlexLinkView(bot, interaction.user.id, start, on_linked)
    await interaction.followup.send(PROMPT, view=view, ephemeral=True)


def _who(user: SeerrUser) -> str:
    return user.plex_username or user.email or user.display_name or f"user #{user.id}"


class PlexLinkView(discord.ui.View):
    def __init__(
        self,
        bot: "VaultRequestrr",
        owner_id: int,
        start: PlexLinkStart,
        on_linked: OnLinked,
    ) -> None:
        super().__init__(timeout=LINK_TIMEOUT)
        self._bot = bot
        self._owner_id = owner_id
        self._start = start
        self._on_linked = on_linked
        self._lock = asyncio.Lock()
        self._done = False
        self.add_item(
            discord.ui.Button(
                label="Sign in with Plex", style=discord.ButtonStyle.link, url=start.auth_url
            )
        )

    @discord.ui.button(label="I've signed in", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if interaction.user.id != self._owner_id:
            await interaction.response.send_message(
                "This sign-in belongs to someone else.", ephemeral=True
            )
            return
        if self._lock.locked() or self._done:
            await interaction.response.defer()
            return
        async with self._lock:
            await interaction.response.defer()
            result = await self._bot.linker.complete_plex_link(
                str(interaction.user.id), self._start
            )

            if result.status is LinkStatus.LINKED and result.user is not None:
                self._done = True
                self.stop()
                await interaction.edit_original_response(
                    content=f"✅ Linked to Seerr account **{_who(result.user)}**.", view=None
                )
                await self._on_linked(interaction, result.user)
                return

            if result.status is LinkStatus.PENDING:
                content = (
                    "⏳ Plex hasn't confirmed your sign-in yet. Click **Sign in with Plex**, "
                    "approve it, then press **I've signed in** again.\n\n" + PROMPT
                )
                await interaction.edit_original_response(content=content, view=self)
            elif result.status is LinkStatus.NOT_FOUND:
                content = (
                    "❌ Your Plex account doesn't have a Seerr account yet.\n"
                    f"Log into Seerr once at {self._bot.seerr_url} (so you get imported "
                    "from Plex), then press **I've signed in** again."
                )
                await interaction.edit_original_response(content=content, view=self)
            elif result.status is LinkStatus.CLAIMED:
                self._done = True
                self.stop()
                await interaction.edit_original_response(
                    content=(
                        "🚫 That Plex account is already linked to a different Discord "
                        "account. Ask an admin if you need it moved."
                    ),
                    view=None,
                )
            else:  # ERROR
                await interaction.edit_original_response(
                    content=f"⚠️ Couldn't finish linking: {result.message}\n\n" + PROMPT,
                    view=self,
                )
