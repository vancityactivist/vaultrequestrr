"""Account linking: resolve a Discord user to a Seerr user.

Users link themselves by signing in to Plex (the PIN OAuth flow), which proves
they own the Plex account. The resulting token is used once to read the
account's id/email/username and is then discarded: it is never stored or logged.

Admins can still remap a link from the dashboard by typing a Plex
username/email (`link_by_identity`); that path is trusted because only the
dashboard admin can reach it.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum, auto
from typing import Awaitable, Callable

from .plex import PlexAuth, PlexError
from .seerr import SeerrClient, SeerrError, SeerrUser
from .store import AccountLink, LinkStore

logger = logging.getLogger(__name__)


class LinkStatus(Enum):
    LINKED = auto()
    NOT_FOUND = auto()  # no Seerr user matched the Plex account
    ERROR = auto()  # Seerr or Plex could not be reached
    PENDING = auto()  # the user hasn't finished signing in to Plex yet
    CLAIMED = auto()  # that Seerr user is already linked to another Discord account


@dataclass(frozen=True)
class LinkResult:
    status: LinkStatus
    user: SeerrUser | None = None
    message: str | None = None


@dataclass(frozen=True)
class PlexLinkStart:
    """A Plex sign-in in progress: send the user to `auth_url`."""

    pin_id: int
    code: str
    auth_url: str


class AccountLinker:
    def __init__(
        self,
        seerr: SeerrClient,
        store: LinkStore,
        *,
        plex_client_id: Callable[[], Awaitable[str]] | None = None,
        plex_auth_factory: Callable[[], PlexAuth] = PlexAuth,
    ) -> None:
        self._seerr = seerr
        self._store = store
        self._plex_client_id = plex_client_id
        self._plex_auth_factory = plex_auth_factory

    async def get_link(self, discord_id: str) -> AccountLink | None:
        return await self._store.get(discord_id)

    async def is_linked(self, discord_id: str) -> bool:
        return await self._store.get(discord_id) is not None

    async def unlink(self, discord_id: str) -> None:
        await self._store.remove(discord_id)

    # -- self-service: verified Plex sign-in -------------------------------

    async def _client_id(self) -> str:
        if self._plex_client_id is None:
            raise PlexError("Plex sign-in is not configured")
        return await self._plex_client_id()

    async def start_plex_link(self) -> PlexLinkStart:
        """Create a Plex login PIN. Raises PlexError if Plex can't be reached."""
        client_id = await self._client_id()
        auth = self._plex_auth_factory()
        try:
            pin_id, code, auth_url = await auth.create_pin(client_id)
        finally:
            await auth.aclose()
        return PlexLinkStart(pin_id=pin_id, code=code, auth_url=auth_url)

    async def complete_plex_link(self, discord_id: str, start: PlexLinkStart) -> LinkResult:
        """Finish a Plex sign-in and link the Seerr user that owns that Plex account."""
        auth = self._plex_auth_factory()
        try:
            client_id = await self._client_id()
            token = await auth.check_pin(start.pin_id, client_id, start.code)
            if not token:
                return LinkResult(LinkStatus.PENDING)
            account = await auth.get_account(token, client_id)
        except PlexError as exc:
            logger.warning("Plex sign-in failed during linking: %s", exc)
            return LinkResult(LinkStatus.ERROR, message=str(exc))
        finally:
            await auth.aclose()

        try:
            user = await self._seerr.find_user_by_plex_account(
                account.id, account.email, account.username
            )
        except SeerrError as exc:
            logger.warning("Seerr lookup failed during linking: %s", exc)
            return LinkResult(LinkStatus.ERROR, message=str(exc))
        if user is None:
            return LinkResult(LinkStatus.NOT_FOUND)

        existing = await self._store.find_other_link(user.id, discord_id)
        if existing is not None:
            logger.warning(
                "Discord %s signed in as Seerr user %s, which is already linked to Discord %s",
                discord_id,
                user.id,
                existing.discord_id,
            )
            return LinkResult(LinkStatus.CLAIMED, user=user)

        await self._save(discord_id, user)
        return LinkResult(LinkStatus.LINKED, user=user)

    # -- admin: trusted remap by typed identity ----------------------------

    async def link_by_identity(self, discord_id: str, plex_identity: str) -> LinkResult:
        """Resolve a typed Plex username/email to a Seerr user and link it.

        Unverified: only for the admin dashboard, never for Discord users.
        """
        try:
            user = await self._seerr.find_user_by_plex_identity(plex_identity)
        except SeerrError as exc:
            logger.warning("Seerr lookup failed during linking: %s", exc)
            return LinkResult(LinkStatus.ERROR, message=str(exc))

        if user is None:
            return LinkResult(LinkStatus.NOT_FOUND)

        await self._save(discord_id, user)
        return LinkResult(LinkStatus.LINKED, user=user)

    async def _save(self, discord_id: str, user: SeerrUser) -> None:
        """Persist the link locally and write the Discord ID back into Seerr."""
        await self._store.save(
            discord_id=discord_id,
            seerr_user_id=user.id,
            plex_username=user.plex_username,
            email=user.email,
        )
        try:
            await self._seerr.add_discord_id(user.id, discord_id)
        except SeerrError as exc:
            logger.warning(
                "Linked Discord %s -> Seerr user %s locally, but write-back failed: %s",
                discord_id,
                user.id,
                exc,
            )
