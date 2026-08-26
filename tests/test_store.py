import pytest

from vaultrequestrr.store import LinkStore


@pytest.fixture
async def store(tmp_path):
    s = LinkStore(str(tmp_path / "links.sqlite3"))
    await s.connect()
    try:
        yield s
    finally:
        await s.close()


@pytest.mark.asyncio
async def test_get_missing_returns_none(store):
    assert await store.get("123") is None


@pytest.mark.asyncio
async def test_save_and_get(store):
    saved = await store.save("123", 7, "plexuser", "p@example.com")
    assert saved.seerr_user_id == 7

    link = await store.get("123")
    assert link is not None
    assert link.external_id == "123"
    assert link.seerr_user_id == 7
    assert link.plex_username == "plexuser"
    assert link.email == "p@example.com"
    assert link.linked_at


@pytest.mark.asyncio
async def test_get_by_seerr_user_reverse_lookup(store):
    await store.save("123", 7, "neo", "neo@example.com")
    link = await store.get_by_seerr_user(7)
    assert link is not None and link.external_id == "123"
    assert await store.get_by_seerr_user(999) is None


@pytest.mark.asyncio
async def test_save_upserts(store):
    await store.save("123", 7, "old", "old@example.com")
    await store.save("123", 9, "new", "new@example.com")
    link = await store.get("123")
    assert link.seerr_user_id == 9
    assert link.plex_username == "new"


@pytest.mark.asyncio
async def test_remove(store):
    await store.save("123", 7, "u", "e")
    await store.remove("123")
    assert await store.get("123") is None


# -- app settings ----------------------------------------------------------


@pytest.mark.asyncio
async def test_app_setting_get_set_upsert(store):
    assert await store.get_setting("seerr_url") is None
    await store.set_setting("seerr_url", "http://a:5055")
    assert await store.get_setting("seerr_url") == "http://a:5055"
    await store.set_setting("seerr_url", "http://b:5055")
    assert await store.get_setting("seerr_url") == "http://b:5055"


# -- tracked requests ------------------------------------------------------


@pytest.mark.asyncio
async def test_get_tracked_and_list_for_user(store):
    await store.add_tracked_request(1, "42", "movie", 603, "The Matrix", None)
    await store.add_tracked_request(2, "42", "tv", 1396, "Breaking Bad", "all")
    await store.add_tracked_request(3, "99", "movie", 27205, "Inception", None)

    one = await store.get_tracked(2)
    assert one is not None and one.title == "Breaking Bad" and one.seasons == "all"
    assert await store.get_tracked(404) is None

    mine = await store.list_tracked_for("42")
    assert {t.request_id for t in mine} == {1, 2}  # filtered by identity
    assert mine[0].request_id == 2  # newest first (created_at DESC, id 2 after id 1)


# -- tracked issues --------------------------------------------------------


@pytest.mark.asyncio
async def test_tracked_issue_roundtrip_and_pending(store):
    await store.add_tracked_issue(
        issue_id=5,
        external_id="123",
        media_type="movie",
        tmdb_id=603,
        title="The Matrix",
        issue_type=1,
        message="no subs",
        status=1,
    )

    pending = await store.pending_issues()
    assert [i.issue_id for i in pending] == [5]
    recent = await store.recent_issues()
    assert recent[0].title == "The Matrix" and recent[0].message == "no subs"

    one = await store.get_tracked_issue(5)
    assert one is not None and one.external_id == "123" and not one.notified_resolved


@pytest.mark.asyncio
async def test_tracked_issue_stores_season_and_episode(store):
    await store.add_tracked_issue(
        issue_id=8, external_id="1", media_type="tv", tmdb_id=95396, title="Severance",
        issue_type=1, message="bad ep", status=1, problem_season=1, problem_episode=2,
    )
    one = await store.get_tracked_issue(8)
    assert one.problem_season == 1 and one.problem_episode == 2


@pytest.mark.asyncio
async def test_mark_issue_resolved_drops_from_pending(store):
    await store.add_tracked_issue(5, "123", "movie", 603, "X", 1, "m", 1)
    await store.mark_issue(5, status=2, notified_resolved=True)

    assert await store.pending_issues() == []
    one = await store.get_tracked_issue(5)
    assert one.status == 2 and one.notified_resolved


@pytest.mark.asyncio
async def test_migration_adds_episode_columns_to_old_db(tmp_path):
    import aiosqlite

    path = str(tmp_path / "old.sqlite3")
    # Simulate a DB created before problem_season/episode existed.
    async with aiosqlite.connect(path) as db:
        await db.execute(
            """
            CREATE TABLE tracked_issues (
                issue_id INTEGER PRIMARY KEY, discord_id TEXT NOT NULL, media_type TEXT,
                tmdb_id INTEGER, title TEXT, issue_type INTEGER, message TEXT, status INTEGER,
                notified_resolved INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT
            )
            """
        )
        await db.commit()

    s = LinkStore(path)
    await s.connect()  # should ALTER in the new columns without error
    try:
        await s.add_tracked_issue(
            1, "1", "tv", 1, "X", 1, "m", 1, problem_season=2, problem_episode=3
        )
        one = await s.get_tracked_issue(1)
        assert one.problem_season == 2 and one.problem_episode == 3
    finally:
        await s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_invite_limit", [True, False])
async def test_migration_rebuilds_legacy_account_links(tmp_path, with_invite_limit):
    """A discord_id-keyed database is rebuilt to (platform, external_id) intact."""
    import aiosqlite

    limit_col = ", invite_limit INTEGER" if with_invite_limit else ""
    limit_insert = ", 5" if with_invite_limit else ""
    path = str(tmp_path / "old.sqlite3")
    async with aiosqlite.connect(path) as db:
        await db.execute(
            f"""
            CREATE TABLE account_links (
                discord_id TEXT PRIMARY KEY, seerr_user_id INTEGER NOT NULL,
                plex_username TEXT, email TEXT, linked_at TEXT NOT NULL{limit_col}
            )
            """
        )
        await db.execute(
            "INSERT INTO account_links VALUES "
            f"('42', 7, 'alice', 'a@e.com', '2026-01-01T00:00:00+00:00'{limit_insert})"
        )
        await db.commit()

    s = LinkStore(path)
    await s.connect()
    try:
        link = await s.get("42")
        assert link is not None and link.platform == "discord"
        assert link.seerr_user_id == 7 and link.plex_username == "alice"
        assert link.invite_limit == (5 if with_invite_limit else None)
        # The same external id on another platform is a separate link now.
        await s.save("42", 9, "bob", "b@e.com", platform="ha")
        assert (await s.get("42", "ha")).seerr_user_id == 9
        assert (await s.get("42")).seerr_user_id == 7
    finally:
        await s.close()


@pytest.mark.asyncio
async def test_platform_scoped_links_and_reverse_lookup_prefers_discord(store):
    await store.save("42", 7, "alice", "a@e.com", platform="ha")
    assert await store.get("42") is None  # discord namespace is separate
    assert (await store.get_by_seerr_user(7)).platform == "ha"
    await store.save("42", 7, "alice", "a@e.com")
    assert (await store.get_by_seerr_user(7)).platform == "discord"
    await store.remove("42", "ha")
    assert await store.get("42", "ha") is None
    assert (await store.get("42")).seerr_user_id == 7


@pytest.mark.asyncio
async def test_tracked_platform_roundtrip(store):
    await store.add_tracked_request(1, "u1", "movie", 603, "M", None, platform="ha")
    await store.add_tracked_request(2, "u1", "movie", 604, "R", None)
    assert (await store.get_tracked(1)).platform == "ha"
    mine = await store.list_tracked_for("u1", platform="ha")
    assert [t.request_id for t in mine] == [1]
    await store.add_tracked_issue(5, "u1", "movie", 603, "M", 1, "m", 1, platform="ha")
    assert (await store.get_tracked_issue(5)).platform == "ha"


# -- API keys ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_key_lifecycle(store):
    key, token = await store.create_api_key("Home Assistant")
    assert token.startswith("vrk_")

    verified = await store.verify_api_key(token)
    assert verified is not None and verified.id == key.id
    assert verified.last_used_at is not None
    assert await store.verify_api_key("vrk_wrong") is None

    listed = await store.list_api_keys()
    assert [k.name for k in listed] == ["Home Assistant"]

    await store.delete_api_key(key.id)
    assert await store.verify_api_key(token) is None
    assert await store.list_api_keys() == []


@pytest.mark.asyncio
async def test_persists_across_reconnect(tmp_path):
    path = str(tmp_path / "links.sqlite3")
    s1 = LinkStore(path)
    await s1.connect()
    await s1.save("123", 42, "u", "e")
    await s1.close()

    s2 = LinkStore(path)
    await s2.connect()
    link = await s2.get("123")
    await s2.close()
    assert link is not None and link.seerr_user_id == 42


@pytest.mark.asyncio
async def test_arr_instance_crud(store):
    inst = await store.add_arr_instance(
        kind="radarr", label="Radarr", base_url="http://r:7878", api_key="k",
    )
    assert inst.id and inst.is_default is False
    fetched = await store.get_arr_instance(inst.id)
    assert fetched is not None and fetched.base_url == "http://r:7878"

    await store.update_arr_instance(
        inst.id, label="Radarr HD", base_url="http://r:7878", api_key="k2", is_4k=True,
    )
    updated = await store.get_arr_instance(inst.id)
    assert updated.label == "Radarr HD" and updated.api_key == "k2" and updated.is_4k

    await store.delete_arr_instance(inst.id)
    assert await store.get_arr_instance(inst.id) is None


@pytest.mark.asyncio
async def test_arr_default_is_unique_per_kind(store):
    a = await store.add_arr_instance(
        kind="radarr", label="HD", base_url="http://a", api_key="k", is_default=True,
    )
    b = await store.add_arr_instance(
        kind="radarr", label="4K", base_url="http://b", api_key="k", is_4k=True, is_default=True,
    )
    # Sonarr default is independent of Radarr's.
    s = await store.add_arr_instance(
        kind="sonarr", label="Sonarr", base_url="http://s", api_key="k", is_default=True,
    )
    radarrs = {i.label: i.is_default for i in await store.list_arr_instances("radarr")}
    assert radarrs == {"HD": False, "4K": True}  # newest default wins
    assert (await store.get_arr_instance(s.id)).is_default is True
    assert len(await store.list_arr_instances()) == 3
    assert len(await store.list_arr_instances("sonarr")) == 1


# -- re-grab lifecycle + issue card copies ----------------------------------


@pytest.mark.asyncio
async def test_regrab_lifecycle_fields(store):
    await store.add_tracked_issue(5, "42", "movie", 603, "M", 1, "m", 1)
    await store.mark_issue(
        5, regrab_state="grabbed", regrab_release="Some.Release",
        regrab_by="99", regrab_at="2026-07-29T00:00:00+00:00",
    )
    one = await store.get_tracked_issue(5)
    assert one.regrab_state == "grabbed"
    assert one.regrab_release == "Some.Release"
    assert one.regrab_by == "99" and one.regrab_at

    waiting = await store.issues_awaiting_import()
    assert [i.issue_id for i in waiting] == [5]

    await store.mark_issue(5, regrab_state="imported")
    assert await store.issues_awaiting_import() == []


@pytest.mark.asyncio
async def test_awaiting_import_excludes_finalised_issues(store):
    await store.add_tracked_issue(5, "42", "movie", 603, "M", 1, "m", 1)
    await store.mark_issue(5, regrab_state="grabbed", notified_resolved=True)
    assert await store.issues_awaiting_import() == []


@pytest.mark.asyncio
async def test_issue_messages_roundtrip(store):
    await store.add_issue_message(5, 100, 1)
    await store.add_issue_message(5, 200, 2)
    await store.add_issue_message(5, 200, 2)  # duplicate is a no-op
    await store.add_issue_message(6, 300, 3)

    records = await store.list_issue_messages(5)
    assert {(r.channel_id, r.message_id) for r in records} == {(100, 1), (200, 2)}

    await store.delete_issue_messages(5)
    assert await store.list_issue_messages(5) == []
    assert len(await store.list_issue_messages(6)) == 1


@pytest.mark.asyncio
async def test_regrab_columns_added_on_migration(tmp_path):
    """A DB created before the re-grab columns shipped gets them on connect."""
    import aiosqlite

    path = str(tmp_path / "old.sqlite3")
    async with aiosqlite.connect(path) as db:
        await db.execute(
            """
            CREATE TABLE tracked_issues (
                issue_id INTEGER PRIMARY KEY, discord_id TEXT NOT NULL,
                media_type TEXT, tmdb_id INTEGER, title TEXT, issue_type INTEGER,
                message TEXT, status INTEGER, notified_resolved INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT
            )
            """
        )
        await db.commit()

    s = LinkStore(path)
    await s.connect()
    try:
        await s.add_tracked_issue(1, "42", "movie", 603, "M", 1, "m", 1)
        await s.mark_issue(1, regrab_state="grabbed")
        assert (await s.get_tracked_issue(1)).regrab_state == "grabbed"
    finally:
        await s.close()


@pytest.mark.asyncio
async def test_remove_resolved_issues_bulk(store):
    await store.add_tracked_issue(1, "42", "movie", 1, "A", 1, "m", 2)  # resolved
    await store.add_tracked_issue(2, "42", "movie", 2, "B", 1, "m", 1)  # open
    await store.add_tracked_issue(3, "42", "movie", 3, "C", 1, "m", 2)  # resolved
    await store.add_issue_message(1, 100, 10)
    await store.add_issue_message(2, 100, 20)

    removed = await store.remove_resolved_issues()

    assert removed == 2
    assert await store.get_tracked_issue(1) is None
    assert await store.get_tracked_issue(3) is None
    assert (await store.get_tracked_issue(2)).title == "B"
    assert await store.list_issue_messages(1) == []      # cards cleaned up too
    assert len(await store.list_issue_messages(2)) == 1  # open issue's kept


@pytest.mark.asyncio
async def test_remove_issue_cleans_card_records(store):
    await store.add_tracked_issue(1, "42", "movie", 1, "A", 1, "m", 2)
    await store.add_issue_message(1, 100, 10)
    await store.remove_issue(1)
    assert await store.get_tracked_issue(1) is None
    assert await store.list_issue_messages(1) == []


@pytest.mark.asyncio
async def test_tracked_request_source_and_prenotified(store):
    await store.add_tracked_request(1, "42", "movie", 603, "The Matrix", None)
    await store.add_tracked_request(
        2, "42", "tv", 1399, "GoT", "1,2",
        source="seerr", notified_available=True,
    )
    await store.add_tracked_request(
        3, "42", "movie", 604, "Reloaded", None,
        source="seerr", notified_declined=True,
    )

    assert (await store.get_tracked(1)).source == "bot"
    web_row = await store.get_tracked(2)
    assert web_row.source == "seerr" and web_row.notified_available

    # Pre-notified adoptions never enter the pending poll set.
    pending = await store.pending_tracked()
    assert [t.request_id for t in pending] == [1]


@pytest.mark.asyncio
async def test_migration_adds_source_column_to_old_db(tmp_path):
    import aiosqlite

    path = str(tmp_path / "old.sqlite3")
    # Simulate a DB created before the source column existed.
    async with aiosqlite.connect(path) as db:
        await db.execute(
            """
            CREATE TABLE tracked_requests (
                request_id INTEGER PRIMARY KEY, discord_id TEXT NOT NULL,
                media_type TEXT NOT NULL, tmdb_id INTEGER, title TEXT, seasons TEXT,
                request_status INTEGER, media_status INTEGER,
                notified_available INTEGER NOT NULL DEFAULT 0,
                notified_declined INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT
            )
            """
        )
        await db.execute(
            "INSERT INTO tracked_requests (request_id, discord_id, media_type, created_at) "
            "VALUES (9, '42', 'movie', 't')"
        )
        await db.commit()

    s = LinkStore(path)
    await s.connect()  # should ALTER in the source column without error
    try:
        assert (await s.get_tracked(9)).source == "bot"  # legacy rows read as bot
        await s.add_tracked_request(10, "42", "movie", 603, "X", None, source="seerr")
        assert (await s.get_tracked(10)).source == "seerr"
    finally:
        await s.close()
