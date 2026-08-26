"""Self-service account linking: resolve a platform identity to a Seerr user.

Works for any platform ('discord' today; 'ha', WhatsApp, Telegram, … use the
same flow): the caller supplies a Plex username/email, we resolve it to a Seerr
account and persist the (platform, external_id) → Seerr link.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum, auto

from .seerr import SeerrClient, SeerrError, SeerrUser
from .store import PLATFORM_DISCORD, AccountLink, LinkStore

logger = logging.getLogger(__name__)


class LinkStatus(Enum):
    LINKED = auto()
    NOT_FOUND = auto()  # no Seerr user matched the provided Plex identity
    ERROR = auto()  # Seerr could not be reached


@dataclass(frozen=True)
class LinkResult:
    status: LinkStatus
    user: SeerrUser | None = None
    message: str | None = None


class AccountLinker:
    def __init__(self, seerr: SeerrClient, store: LinkStore) -> None:
        self._seerr = seerr
        self._store = store

    async def get_link(
        self, external_id: str, platform: str = PLATFORM_DISCORD
    ) -> AccountLink | None:
        return await self._store.get(external_id, platform)

    async def is_linked(
        self, external_id: str, platform: str = PLATFORM_DISCORD
    ) -> bool:
        return await self._store.get(external_id, platform) is not None

    async def link(
        self,
        external_id: str,
        plex_identity: str,
        platform: str = PLATFORM_DISCORD,
    ) -> LinkResult:
        """Resolve `plex_identity` to a Seerr user and persist the link.

        On success the link is saved locally. For Discord identities the
        Discord ID is also written back into the Seerr user's notification
        settings (best effort — a write-back failure does not fail the link).
        """
        try:
            user = await self._seerr.find_user_by_plex_identity(plex_identity)
        except SeerrError as exc:
            logger.warning("Seerr lookup failed during linking: %s", exc)
            return LinkResult(LinkStatus.ERROR, message=str(exc))

        if user is None:
            return LinkResult(LinkStatus.NOT_FOUND)

        await self._store.save(
            external_id=external_id,
            seerr_user_id=user.id,
            plex_username=user.plex_username,
            email=user.email,
            platform=platform,
        )

        if platform == PLATFORM_DISCORD:
            try:
                await self._seerr.add_discord_id(user.id, external_id)
            except SeerrError as exc:
                logger.warning(
                    "Linked Discord %s -> Seerr user %s locally, but write-back failed: %s",
                    external_id,
                    user.id,
                    exc,
                )

        return LinkResult(LinkStatus.LINKED, user=user)

    async def unlink(self, external_id: str, platform: str = PLATFORM_DISCORD) -> None:
        await self._store.remove(external_id, platform)
