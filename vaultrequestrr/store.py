"""Persistent account-link + tracking storage (SQLite via aiosqlite).

Identities are platform-scoped: every link and tracked record carries a
(platform, external_id) pair — 'discord' plus the Discord user id today, with
'ha' (Home Assistant) and future platforms (WhatsApp, Telegram, …) using the
same columns. Legacy databases keyed by discord_id alone are migrated in place
on connect.
"""
from __future__ import annotations

import hashlib
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone

import aiosqlite

# The default platform for identities written by the Discord bot.
PLATFORM_DISCORD = "discord"

_ACCOUNT_LINKS_TABLE = """
CREATE TABLE IF NOT EXISTS account_links (
    platform       TEXT NOT NULL DEFAULT 'discord',
    external_id    TEXT NOT NULL,
    seerr_user_id  INTEGER NOT NULL,
    plex_username  TEXT,
    email          TEXT,
    linked_at      TEXT NOT NULL,
    invite_limit   INTEGER,
    PRIMARY KEY (platform, external_id)
);
"""

_SCHEMA = _ACCOUNT_LINKS_TABLE + """
CREATE TABLE IF NOT EXISTS tracked_requests (
    request_id          INTEGER PRIMARY KEY,
    external_id         TEXT NOT NULL,
    platform            TEXT NOT NULL DEFAULT 'discord',
    media_type          TEXT NOT NULL,
    tmdb_id             INTEGER,
    title               TEXT,
    seasons             TEXT,
    request_status      INTEGER,
    media_status        INTEGER,
    notified_available  INTEGER NOT NULL DEFAULT 0,
    notified_declined   INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL,
    updated_at          TEXT,
    source              TEXT NOT NULL DEFAULT 'bot'
);

CREATE TABLE IF NOT EXISTS app_settings (
    key    TEXT PRIMARY KEY,
    value  TEXT
);

CREATE TABLE IF NOT EXISTS tracked_issues (
    issue_id            INTEGER PRIMARY KEY,
    external_id         TEXT NOT NULL,
    platform            TEXT NOT NULL DEFAULT 'discord',
    media_type          TEXT,
    tmdb_id             INTEGER,
    title               TEXT,
    issue_type          INTEGER,
    message             TEXT,
    status              INTEGER,
    problem_season      INTEGER,
    problem_episode     INTEGER,
    notified_resolved   INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL,
    updated_at          TEXT
);

CREATE TABLE IF NOT EXISTS invites (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    inviter_discord_id  TEXT NOT NULL,
    invited_email       TEXT NOT NULL,
    status              TEXT NOT NULL,
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS issue_messages (
    issue_id    INTEGER NOT NULL,
    channel_id  INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    PRIMARY KEY (issue_id, message_id)
);

CREATE TABLE IF NOT EXISTS arr_instances (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,            -- 'radarr' | 'sonarr'
    label       TEXT NOT NULL,
    base_url    TEXT NOT NULL,
    api_key     TEXT NOT NULL,
    is_4k       INTEGER NOT NULL DEFAULT 0,
    is_default  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_keys (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    token_hash    TEXT NOT NULL UNIQUE,
    created_at    TEXT NOT NULL,
    last_used_at  TEXT
);

CREATE TABLE IF NOT EXISTS outbound_webhooks (
    id          TEXT PRIMARY KEY,
    url         TEXT NOT NULL,
    secret      TEXT NOT NULL,               -- HMAC signing key (kept to sign each delivery)
    created_at  TEXT NOT NULL
);
"""

# Columns added after the table first shipped; applied idempotently on connect
# (after the platform-identity rebuild/renames below).
_MIGRATIONS = {
    "tracked_issues": {
        "problem_season": "INTEGER",
        "problem_episode": "INTEGER",
        # Re-grab lifecycle: 'grabbed' (waiting for import), 'imported', 'failed'.
        "regrab_state": "TEXT",
        "regrab_release": "TEXT",
        "regrab_by": "TEXT",
        "regrab_at": "TEXT",
    },
    "tracked_requests": {
        # Where the request came from: 'bot' (submitted via Discord),
        # 'seerr' (made in the Seerr web UI and adopted by the notifier),
        # or 'api' (submitted through the /api/v1 REST API).
        "source": "TEXT NOT NULL DEFAULT 'bot'",
    },
}

# Legacy identity columns renamed when identities became platform-scoped, plus
# the platform column each table gained alongside the rename.
_IDENTITY_RENAMES = {
    "tracked_requests": ("discord_id", "external_id"),
    "tracked_issues": ("discord_id", "external_id"),
}
_IDENTITY_PLATFORM_COLUMNS = ("tracked_requests", "tracked_issues")


@dataclass(frozen=True)
class AccountLink:
    external_id: str
    seerr_user_id: int
    plex_username: str | None
    email: str | None
    linked_at: str
    invite_limit: int | None = None
    platform: str = PLATFORM_DISCORD


@dataclass(frozen=True)
class TrackedRequest:
    request_id: int
    external_id: str
    media_type: str
    tmdb_id: int | None
    title: str | None
    seasons: str | None
    request_status: int | None
    media_status: int | None
    notified_available: bool
    notified_declined: bool
    created_at: str
    updated_at: str | None
    source: str = "bot"  # 'bot', 'seerr' (adopted web-UI request), or 'api'
    platform: str = PLATFORM_DISCORD


@dataclass(frozen=True)
class TrackedIssue:
    issue_id: int
    external_id: str
    media_type: str | None
    tmdb_id: int | None
    title: str | None
    issue_type: int | None
    message: str | None
    status: int | None
    problem_season: int | None
    problem_episode: int | None
    notified_resolved: bool
    created_at: str
    updated_at: str | None
    regrab_state: str | None = None
    regrab_release: str | None = None
    regrab_by: str | None = None
    regrab_at: str | None = None
    platform: str = PLATFORM_DISCORD


@dataclass(frozen=True)
class IssueMessage:
    """One broadcast copy of an issue card (admin DM or channel post)."""
    issue_id: int
    channel_id: int
    message_id: int


@dataclass(frozen=True)
class InviteRecord:
    id: int
    inviter_discord_id: str
    invited_email: str
    status: str
    created_at: str


@dataclass(frozen=True)
class ApiKey:
    """A bearer key for the /api/v1 REST API (only its hash is stored)."""
    id: str
    name: str
    created_at: str
    last_used_at: str | None = None


@dataclass(frozen=True)
class OutboundWebhook:
    """A URL that receives signed event payloads (e.g. a Home Assistant webhook)."""
    id: str
    url: str
    secret: str
    created_at: str


@dataclass(frozen=True)
class ArrInstance:
    """A VaultRequestrr-owned Radarr/Sonarr connection (creds we manage)."""
    id: str
    kind: str  # "radarr" or "sonarr"
    label: str
    base_url: str
    api_key: str
    is_4k: bool
    is_default: bool
    created_at: str


class LinkStore:
    def __init__(self, database_path: str) -> None:
        self._path = database_path
        self._db: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        directory = os.path.dirname(self._path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._db = await aiosqlite.connect(self._path)
        self._db.row_factory = aiosqlite.Row
        await self._db.executescript(_SCHEMA)
        await self._apply_migrations()
        await self._db.commit()

    async def _apply_migrations(self) -> None:
        """Bring a pre-existing database up to the current schema (idempotent)."""
        await self._migrate_platform_identities()
        for table, columns in _MIGRATIONS.items():
            existing = await self._columns(table)
            for name, decl in columns.items():
                if name not in existing:
                    await self._db.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {decl}"
                    )

    async def _columns(self, table: str) -> set[str]:
        async with self._db.execute(f"PRAGMA table_info({table})") as cursor:
            return {row["name"] for row in await cursor.fetchall()}

    async def _migrate_platform_identities(self) -> None:
        """Move a legacy Discord-keyed database to platform-scoped identities.

        account_links needs a rebuild (its primary key changes from discord_id
        to (platform, external_id)); the tracked tables keep their primary keys,
        so a column rename plus a new platform column is enough.
        """
        links = await self._columns("account_links")
        if "discord_id" in links:
            invite_limit = "invite_limit" if "invite_limit" in links else "NULL"
            await self._db.execute(
                "ALTER TABLE account_links RENAME TO account_links_legacy"
            )
            await self._db.execute(_ACCOUNT_LINKS_TABLE)
            await self._db.execute(
                f"""
                INSERT INTO account_links
                    (platform, external_id, seerr_user_id, plex_username, email,
                     linked_at, invite_limit)
                SELECT '{PLATFORM_DISCORD}', discord_id, seerr_user_id,
                       plex_username, email, linked_at, {invite_limit}
                FROM account_links_legacy
                """
            )
            await self._db.execute("DROP TABLE account_links_legacy")

        for table, (old, new) in _IDENTITY_RENAMES.items():
            if old in await self._columns(table):
                await self._db.execute(
                    f"ALTER TABLE {table} RENAME COLUMN {old} TO {new}"
                )
        for table in _IDENTITY_PLATFORM_COLUMNS:
            if "platform" not in await self._columns(table):
                await self._db.execute(
                    f"ALTER TABLE {table} ADD COLUMN platform TEXT NOT NULL "
                    f"DEFAULT '{PLATFORM_DISCORD}'"
                )

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    @property
    def _conn(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("LinkStore.connect() must be called before use")
        return self._db

    async def get(
        self, external_id: str, platform: str = PLATFORM_DISCORD
    ) -> AccountLink | None:
        async with self._conn.execute(
            "SELECT * FROM account_links WHERE platform = ? AND external_id = ?",
            (platform, external_id),
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_link(row) if row else None

    async def save(
        self,
        external_id: str,
        seerr_user_id: int,
        plex_username: str | None,
        email: str | None,
        *,
        platform: str = PLATFORM_DISCORD,
    ) -> AccountLink:
        linked_at = datetime.now(timezone.utc).isoformat()
        await self._conn.execute(
            """
            INSERT INTO account_links
                (platform, external_id, seerr_user_id, plex_username, email, linked_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(platform, external_id) DO UPDATE SET
                seerr_user_id = excluded.seerr_user_id,
                plex_username = excluded.plex_username,
                email = excluded.email,
                linked_at = excluded.linked_at
            """,
            (platform, external_id, seerr_user_id, plex_username, email, linked_at),
        )
        await self._conn.commit()
        return AccountLink(
            external_id, seerr_user_id, plex_username, email, linked_at,
            platform=platform,
        )

    async def get_by_seerr_user(self, seerr_user_id: int) -> AccountLink | None:
        """Reverse lookup: a link for this Seerr user, preferring Discord.

        One person can hold links on several platforms; adoption/DM code wants
        the Discord one when it exists (that's the platform we can DM).
        """
        async with self._conn.execute(
            "SELECT * FROM account_links WHERE seerr_user_id = ? "
            "ORDER BY CASE platform WHEN ? THEN 0 ELSE 1 END, linked_at DESC LIMIT 1",
            (seerr_user_id, PLATFORM_DISCORD),
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_link(row) if row else None

    async def find_other_link(
        self, seerr_user_id: int, external_id: str, platform: str = PLATFORM_DISCORD
    ) -> AccountLink | None:
        """A link to `seerr_user_id` held by a *different* identity on the same platform."""
        async with self._conn.execute(
            "SELECT * FROM account_links"
            " WHERE seerr_user_id = ? AND platform = ? AND external_id != ? LIMIT 1",
            (seerr_user_id, platform, external_id),
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_link(row) if row else None

    async def remove(self, external_id: str, platform: str = PLATFORM_DISCORD) -> None:
        await self._conn.execute(
            "DELETE FROM account_links WHERE platform = ? AND external_id = ?",
            (platform, external_id),
        )
        await self._conn.commit()

    async def list_links(self) -> list[AccountLink]:
        async with self._conn.execute(
            "SELECT * FROM account_links ORDER BY linked_at DESC"
        ) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_link(row) for row in rows]

    # -- tracked requests (notifications + activity log) -------------------

    async def add_tracked_request(
        self,
        request_id: int,
        external_id: str,
        media_type: str,
        tmdb_id: int | None,
        title: str | None,
        seasons: str | None,
        *,
        platform: str = PLATFORM_DISCORD,
        source: str = "bot",
        notified_available: bool = False,
        notified_declined: bool = False,
    ) -> None:
        """Track a request for availability notifications.

        The notified flags let the external-request backfill adopt requests
        that are already in a terminal state without triggering a DM for them.
        """
        now = datetime.now(timezone.utc).isoformat()
        await self._conn.execute(
            """
            INSERT INTO tracked_requests
                (request_id, external_id, platform, media_type, tmdb_id, title, seasons,
                 notified_available, notified_declined, created_at, updated_at, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(request_id) DO UPDATE SET
                external_id = excluded.external_id,
                platform = excluded.platform,
                title = excluded.title,
                seasons = excluded.seasons
            """,
            (request_id, external_id, platform, media_type, tmdb_id, title, seasons,
             1 if notified_available else 0, 1 if notified_declined else 0,
             now, now, source),
        )
        await self._conn.commit()

    async def pending_tracked(self) -> list[TrackedRequest]:
        async with self._conn.execute(
            """
            SELECT * FROM tracked_requests
            WHERE notified_available = 0 AND notified_declined = 0
            ORDER BY created_at ASC
            """
        ) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_tracked(row) for row in rows]

    async def recent_tracked(self, limit: int = 50) -> list[TrackedRequest]:
        async with self._conn.execute(
            "SELECT * FROM tracked_requests ORDER BY created_at DESC LIMIT ?", (limit,)
        ) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_tracked(row) for row in rows]

    async def get_tracked(self, request_id: int) -> TrackedRequest | None:
        async with self._conn.execute(
            "SELECT * FROM tracked_requests WHERE request_id = ?", (request_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_tracked(row) if row else None

    async def list_tracked_for(
        self, external_id: str, limit: int = 25, platform: str = PLATFORM_DISCORD
    ) -> list[TrackedRequest]:
        """A user's own recent requests (newest first) for the /myrequests command."""
        async with self._conn.execute(
            "SELECT * FROM tracked_requests WHERE platform = ? AND external_id = ? "
            "ORDER BY created_at DESC, request_id DESC LIMIT ?",
            (platform, external_id, limit),
        ) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_tracked(row) for row in rows]

    async def mark_tracked(
        self,
        request_id: int,
        *,
        request_status: int | None = None,
        media_status: int | None = None,
        notified_available: bool | None = None,
        notified_declined: bool | None = None,
    ) -> None:
        sets = ["updated_at = ?"]
        params: list[object] = [datetime.now(timezone.utc).isoformat()]
        if request_status is not None:
            sets.append("request_status = ?")
            params.append(request_status)
        if media_status is not None:
            sets.append("media_status = ?")
            params.append(media_status)
        if notified_available is not None:
            sets.append("notified_available = ?")
            params.append(1 if notified_available else 0)
        if notified_declined is not None:
            sets.append("notified_declined = ?")
            params.append(1 if notified_declined else 0)
        params.append(request_id)
        await self._conn.execute(
            f"UPDATE tracked_requests SET {', '.join(sets)} WHERE request_id = ?", params
        )
        await self._conn.commit()

    async def remove_tracked(self, request_id: int) -> None:
        await self._conn.execute(
            "DELETE FROM tracked_requests WHERE request_id = ?", (request_id,)
        )
        await self._conn.commit()

    # -- app settings (web-editable overrides, persisted across restarts) --

    async def get_setting(self, key: str) -> str | None:
        async with self._conn.execute(
            "SELECT value FROM app_settings WHERE key = ?", (key,)
        ) as cursor:
            row = await cursor.fetchone()
        return row["value"] if row else None

    async def set_setting(self, key: str, value: str) -> None:
        await self._conn.execute(
            """
            INSERT INTO app_settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )
        await self._conn.commit()

    # -- tracked issues (resolution notifications + dashboard) -------------

    async def add_tracked_issue(
        self,
        issue_id: int,
        external_id: str,
        media_type: str | None,
        tmdb_id: int | None,
        title: str | None,
        issue_type: int | None,
        message: str | None,
        status: int | None,
        problem_season: int | None = None,
        problem_episode: int | None = None,
        *,
        platform: str = PLATFORM_DISCORD,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self._conn.execute(
            """
            INSERT INTO tracked_issues
                (issue_id, external_id, platform, media_type, tmdb_id, title, issue_type,
                 message, status, problem_season, problem_episode, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(issue_id) DO UPDATE SET
                external_id = excluded.external_id,
                platform = excluded.platform,
                title = excluded.title,
                issue_type = excluded.issue_type,
                message = excluded.message,
                status = excluded.status,
                problem_season = excluded.problem_season,
                problem_episode = excluded.problem_episode
            """,
            (issue_id, external_id, platform, media_type, tmdb_id, title, issue_type,
             message, status, problem_season, problem_episode, now, now),
        )
        await self._conn.commit()

    async def pending_issues(self) -> list[TrackedIssue]:
        async with self._conn.execute(
            """
            SELECT * FROM tracked_issues
            WHERE notified_resolved = 0
            ORDER BY created_at ASC
            """
        ) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_tracked_issue(row) for row in rows]

    async def recent_issues(self, limit: int = 100) -> list[TrackedIssue]:
        async with self._conn.execute(
            "SELECT * FROM tracked_issues ORDER BY created_at DESC LIMIT ?", (limit,)
        ) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_tracked_issue(row) for row in rows]

    async def get_tracked_issue(self, issue_id: int) -> TrackedIssue | None:
        async with self._conn.execute(
            "SELECT * FROM tracked_issues WHERE issue_id = ?", (issue_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_tracked_issue(row) if row else None

    async def mark_issue(
        self,
        issue_id: int,
        *,
        status: int | None = None,
        notified_resolved: bool | None = None,
        regrab_state: str | None = None,
        regrab_release: str | None = None,
        regrab_by: str | None = None,
        regrab_at: str | None = None,
    ) -> None:
        sets = ["updated_at = ?"]
        params: list[object] = [datetime.now(timezone.utc).isoformat()]
        if status is not None:
            sets.append("status = ?")
            params.append(status)
        if notified_resolved is not None:
            sets.append("notified_resolved = ?")
            params.append(1 if notified_resolved else 0)
        for column, value in (
            ("regrab_state", regrab_state),
            ("regrab_release", regrab_release),
            ("regrab_by", regrab_by),
            ("regrab_at", regrab_at),
        ):
            if value is not None:
                sets.append(f"{column} = ?")
                params.append(value)
        params.append(issue_id)
        await self._conn.execute(
            f"UPDATE tracked_issues SET {', '.join(sets)} WHERE issue_id = ?", params
        )
        await self._conn.commit()

    async def issues_awaiting_import(self) -> list[TrackedIssue]:
        """Issues whose re-grab was pushed to the download client but hasn't imported."""
        async with self._conn.execute(
            """
            SELECT * FROM tracked_issues
            WHERE regrab_state = 'grabbed' AND notified_resolved = 0
            ORDER BY created_at ASC
            """
        ) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_tracked_issue(row) for row in rows]

    # -- issue card copies (for syncing outcomes across every admin's card) --

    async def add_issue_message(
        self, issue_id: int, channel_id: int, message_id: int
    ) -> None:
        await self._conn.execute(
            """
            INSERT INTO issue_messages (issue_id, channel_id, message_id)
            VALUES (?, ?, ?)
            ON CONFLICT(issue_id, message_id) DO NOTHING
            """,
            (issue_id, channel_id, message_id),
        )
        await self._conn.commit()

    async def list_issue_messages(self, issue_id: int) -> list[IssueMessage]:
        async with self._conn.execute(
            "SELECT * FROM issue_messages WHERE issue_id = ?", (issue_id,)
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            IssueMessage(row["issue_id"], row["channel_id"], row["message_id"])
            for row in rows
        ]

    async def delete_issue_messages(self, issue_id: int) -> None:
        await self._conn.execute(
            "DELETE FROM issue_messages WHERE issue_id = ?", (issue_id,)
        )
        await self._conn.commit()

    async def remove_issue(self, issue_id: int) -> None:
        await self._conn.execute(
            "DELETE FROM tracked_issues WHERE issue_id = ?", (issue_id,)
        )
        await self._conn.execute(
            "DELETE FROM issue_messages WHERE issue_id = ?", (issue_id,)
        )
        await self._conn.commit()

    async def remove_resolved_issues(self) -> int:
        """Delete every resolved issue (and its card records); returns the count."""
        await self._conn.execute(
            """
            DELETE FROM issue_messages WHERE issue_id IN
                (SELECT issue_id FROM tracked_issues WHERE status = 2)
            """
        )
        cursor = await self._conn.execute(
            "DELETE FROM tracked_issues WHERE status = 2"  # ISSUE_RESOLVED
        )
        await self._conn.commit()
        return cursor.rowcount or 0

    # -- Plex invites (per-user quota + audit) -----------------------------

    async def add_invite(
        self, inviter_discord_id: str, invited_email: str, status: str
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        await self._conn.execute(
            """
            INSERT INTO invites (inviter_discord_id, invited_email, status, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (inviter_discord_id, invited_email, status, now),
        )
        await self._conn.commit()

    async def count_invites(self, inviter_discord_id: str) -> int:
        """Count successful invites a user has sent (failures don't burn quota)."""
        async with self._conn.execute(
            "SELECT COUNT(*) AS n FROM invites WHERE inviter_discord_id = ? AND status = 'sent'",
            (inviter_discord_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    async def recent_invites(self, limit: int = 100) -> list[InviteRecord]:
        async with self._conn.execute(
            "SELECT * FROM invites ORDER BY created_at DESC LIMIT ?", (limit,)
        ) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_invite(row) for row in rows]

    async def invites_sent_total(self) -> int:
        async with self._conn.execute(
            "SELECT COUNT(*) AS n FROM invites WHERE status = 'sent'"
        ) as cursor:
            row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    async def set_invite_limit(
        self, external_id: str, limit: int | None, platform: str = PLATFORM_DISCORD
    ) -> None:
        """Set (or clear, with None) a per-user invite cap override."""
        await self._conn.execute(
            "UPDATE account_links SET invite_limit = ? WHERE platform = ? AND external_id = ?",
            (limit, platform, external_id),
        )
        await self._conn.commit()

    # -- API keys (bearer auth for /api/v1) --------------------------------

    async def create_api_key(self, name: str) -> tuple[ApiKey, str]:
        """Mint a new API key; returns (record, raw token). The token is shown
        once and only its SHA-256 hash is stored."""
        import uuid

        token = "vrk_" + secrets.token_urlsafe(32)
        key = ApiKey(
            id=str(uuid.uuid4()),
            name=name,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        await self._conn.execute(
            "INSERT INTO api_keys (id, name, token_hash, created_at) VALUES (?, ?, ?, ?)",
            (key.id, key.name, _hash_token(token), key.created_at),
        )
        await self._conn.commit()
        return key, token

    async def list_api_keys(self) -> list[ApiKey]:
        async with self._conn.execute(
            "SELECT * FROM api_keys ORDER BY created_at DESC"
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            ApiKey(row["id"], row["name"], row["created_at"], row["last_used_at"])
            for row in rows
        ]

    async def delete_api_key(self, key_id: str) -> None:
        await self._conn.execute("DELETE FROM api_keys WHERE id = ?", (key_id,))
        await self._conn.commit()

    async def verify_api_key(self, token: str) -> ApiKey | None:
        """The key matching this bearer token, or None. Stamps last_used_at."""
        async with self._conn.execute(
            "SELECT * FROM api_keys WHERE token_hash = ?", (_hash_token(token),)
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        now = datetime.now(timezone.utc).isoformat()
        await self._conn.execute(
            "UPDATE api_keys SET last_used_at = ? WHERE id = ?", (now, row["id"])
        )
        await self._conn.commit()
        return ApiKey(row["id"], row["name"], row["created_at"], now)

    # -- outbound webhooks (event push to HA and friends) ------------------

    async def add_outbound_webhook(self, url: str) -> OutboundWebhook:
        """Register a webhook; the returned secret signs every delivery to it."""
        import uuid

        hook = OutboundWebhook(
            id=str(uuid.uuid4()),
            url=url,
            secret=secrets.token_urlsafe(32),
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        await self._conn.execute(
            "INSERT INTO outbound_webhooks (id, url, secret, created_at) VALUES (?, ?, ?, ?)",
            (hook.id, hook.url, hook.secret, hook.created_at),
        )
        await self._conn.commit()
        return hook

    async def list_outbound_webhooks(self) -> list[OutboundWebhook]:
        async with self._conn.execute(
            "SELECT * FROM outbound_webhooks ORDER BY created_at"
        ) as cursor:
            rows = await cursor.fetchall()
        return [
            OutboundWebhook(row["id"], row["url"], row["secret"], row["created_at"])
            for row in rows
        ]

    async def remove_outbound_webhook(self, hook_id: str) -> None:
        await self._conn.execute(
            "DELETE FROM outbound_webhooks WHERE id = ?", (hook_id,)
        )
        await self._conn.commit()

    # -- Radarr/Sonarr instances (VaultRequestrr-owned connections) --------

    async def list_arr_instances(self, kind: str | None = None) -> list[ArrInstance]:
        if kind:
            sql = "SELECT * FROM arr_instances WHERE kind = ? ORDER BY label"
            args: tuple[object, ...] = (kind,)
        else:
            sql = "SELECT * FROM arr_instances ORDER BY kind, label"
            args = ()
        async with self._conn.execute(sql, args) as cursor:
            rows = await cursor.fetchall()
        return [_row_to_arr(row) for row in rows]

    async def get_arr_instance(self, instance_id: str) -> ArrInstance | None:
        async with self._conn.execute(
            "SELECT * FROM arr_instances WHERE id = ?", (instance_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return _row_to_arr(row) if row else None

    async def add_arr_instance(
        self,
        *,
        kind: str,
        label: str,
        base_url: str,
        api_key: str,
        is_4k: bool = False,
        is_default: bool = False,
    ) -> ArrInstance:
        import uuid

        instance_id = str(uuid.uuid4())
        created_at = datetime.now(timezone.utc).isoformat()
        if is_default:
            await self._clear_default(kind)
        await self._conn.execute(
            """
            INSERT INTO arr_instances
                (id, kind, label, base_url, api_key, is_4k, is_default, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (instance_id, kind, label, base_url, api_key,
             1 if is_4k else 0, 1 if is_default else 0, created_at),
        )
        await self._conn.commit()
        return ArrInstance(
            instance_id, kind, label, base_url, api_key, is_4k, is_default, created_at
        )

    async def update_arr_instance(
        self,
        instance_id: str,
        *,
        label: str,
        base_url: str,
        api_key: str,
        is_4k: bool = False,
        is_default: bool = False,
    ) -> None:
        existing = await self.get_arr_instance(instance_id)
        if existing is None:
            return
        if is_default:
            await self._clear_default(existing.kind)
        await self._conn.execute(
            """
            UPDATE arr_instances
            SET label = ?, base_url = ?, api_key = ?, is_4k = ?, is_default = ?
            WHERE id = ?
            """,
            (label, base_url, api_key, 1 if is_4k else 0,
             1 if is_default else 0, instance_id),
        )
        await self._conn.commit()

    async def delete_arr_instance(self, instance_id: str) -> None:
        await self._conn.execute(
            "DELETE FROM arr_instances WHERE id = ?", (instance_id,)
        )
        await self._conn.commit()

    async def _clear_default(self, kind: str) -> None:
        await self._conn.execute(
            "UPDATE arr_instances SET is_default = 0 WHERE kind = ?", (kind,)
        )


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _row_to_tracked(row: aiosqlite.Row) -> TrackedRequest:
    keys = row.keys()
    return TrackedRequest(
        request_id=row["request_id"],
        external_id=row["external_id"],
        platform=row["platform"] if "platform" in keys else PLATFORM_DISCORD,
        media_type=row["media_type"],
        tmdb_id=row["tmdb_id"],
        title=row["title"],
        seasons=row["seasons"],
        request_status=row["request_status"],
        media_status=row["media_status"],
        notified_available=bool(row["notified_available"]),
        notified_declined=bool(row["notified_declined"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        source=(row["source"] if "source" in keys else None) or "bot",
    )


def _row_to_tracked_issue(row: aiosqlite.Row) -> TrackedIssue:
    keys = row.keys()
    return TrackedIssue(
        issue_id=row["issue_id"],
        external_id=row["external_id"],
        platform=row["platform"] if "platform" in keys else PLATFORM_DISCORD,
        media_type=row["media_type"],
        tmdb_id=row["tmdb_id"],
        title=row["title"],
        issue_type=row["issue_type"],
        message=row["message"],
        status=row["status"],
        problem_season=row["problem_season"],
        problem_episode=row["problem_episode"],
        notified_resolved=bool(row["notified_resolved"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        regrab_state=row["regrab_state"],
        regrab_release=row["regrab_release"],
        regrab_by=row["regrab_by"],
        regrab_at=row["regrab_at"],
    )


def _row_to_invite(row: aiosqlite.Row) -> InviteRecord:
    return InviteRecord(
        id=row["id"],
        inviter_discord_id=row["inviter_discord_id"],
        invited_email=row["invited_email"],
        status=row["status"],
        created_at=row["created_at"],
    )


def _row_to_arr(row: aiosqlite.Row) -> ArrInstance:
    return ArrInstance(
        id=row["id"],
        kind=row["kind"],
        label=row["label"],
        base_url=row["base_url"],
        api_key=row["api_key"],
        is_4k=bool(row["is_4k"]),
        is_default=bool(row["is_default"]),
        created_at=row["created_at"],
    )


def _row_to_link(row: aiosqlite.Row) -> AccountLink:
    keys = row.keys()
    return AccountLink(
        external_id=row["external_id"],
        platform=row["platform"] if "platform" in keys else PLATFORM_DISCORD,
        seerr_user_id=row["seerr_user_id"],
        plex_username=row["plex_username"],
        email=row["email"],
        linked_at=row["linked_at"],
        invite_limit=row["invite_limit"] if "invite_limit" in keys else None,
    )
