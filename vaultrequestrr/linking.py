"""Account linking: resolve a platform identity to a Seerr user.

Links are keyed by (platform, external_id): 'discord' today, with 'ha' and
others added through the REST API. Discord users link themselves by signing in to Plex (the PIN OAuth flow), which proves
they own the Plex account. The resulting token is used once to read the
account's id/email/username and is then discarded: it is never stored or logged.

Admins can still link by typing a Plex username/email (`link_by_identity`),
from the dashboard or the REST API; that path is trusted because only the
dashboard admin, or a client holding an admin-minted API key, can reach it.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum, auto
from typing import Awaitable, Callable

from .plex import PlexAuth, PlexError
from .seerr import SeerrClient, SeerrError, SeerrUser
from .store import PLATFORM_DISCORD, AccountLink, LinkStore

logger = logging.getLogger(__name__)


class LinkStatus(Enum):
    LINKED = auto()
    NOT_FOUND = auto()  # no Seerr user matched the Plex account
    ERROR = auto()  # Seerr or Plex could not be reached
    PENDING = auto()  # the user hasn't finished signing in to Plex yet
    CLAIMED = auto()  # that Seerr user is already linked to another identity on this platform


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

    async def get_link(
        self, external_id: str, platform: str = PLATFORM_DISCORD
    ) -> AccountLink | None:
        return await self._store.get(external_id, platform)

    async def is_linked(self, external_id: str, platform: str = PLATFORM_DISCORD) -> bool:
        return await self._store.get(external_id, platform) is not None

    async def unlink(self, external_id: str, platform: str = PLATFORM_DISCORD) -> None:
        await self._store.remove(external_id, platform)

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

    async def complete_plex_link(
        self, external_id: str, start: PlexLinkStart, platform: str = PLATFORM_DISCORD
    ) -> LinkResult:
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

        existing = await self._store.find_other_link(user.id, external_id, platform)
        if existing is not None:
            logger.warning(
                "%s %s signed in as Seerr user %s, which is already linked to %s %s",
                platform,
                external_id,
                user.id,
                platform,
                existing.external_id,
            )
            return LinkResult(LinkStatus.CLAIMED, user=user)

        await self._save(external_id, user, platform)
        return LinkResult(LinkStatus.LINKED, user=user)

    # -- admin: trusted remap by typed identity ----------------------------

    async def link_by_identity(
        self, external_id: str, plex_identity: str, platform: str = PLATFORM_DISCORD
    ) -> LinkResult:
        """Resolve a typed Plex username/email to a Seerr user and link it.

        Unverified: only for the admin dashboard and the API-key-protected REST
        API, never for self-service by end users.
        """
        try:
            user = await self._seerr.find_user_by_plex_identity(plex_identity)
        except SeerrError as exc:
            logger.warning("Seerr lookup failed during linking: %s", exc)
            return LinkResult(LinkStatus.ERROR, message=str(exc))

        if user is None:
            return LinkResult(LinkStatus.NOT_FOUND)

        await self._save(external_id, user, platform)
        return LinkResult(LinkStatus.LINKED, user=user)

    async def _save(self, external_id: str, user: SeerrUser, platform: str) -> None:
        """Persist the link; for Discord, also write the ID back into Seerr."""
        await self._store.save(
            external_id=external_id,
            seerr_user_id=user.id,
            plex_username=user.plex_username,
            email=user.email,
            platform=platform,
        )
        if platform != PLATFORM_DISCORD:
            return
        try:
            await self._seerr.add_discord_id(user.id, external_id)
        except SeerrError as exc:
            logger.warning(
                "Linked Discord %s -> Seerr user %s locally, but write-back failed: %s",
                external_id,
                user.id,
                exc,
            )
