"""Group schema and binding of Telegram-confirmed conversations."""

import sqlite3

from core.events import GroupRoute


def add_columns(conn: sqlite3.Connection, table: str, **definitions: str) -> None:
    """Upgrade a table under the schema write lock using internal names only."""
    columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    for column, definition in definitions.items():
        if column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_groups(conn: sqlite3.Connection) -> None:
    """Install on first run or migrate without inferring chat types from IDs."""
    conn.executescript("""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS group_access (
            chat_id TEXT PRIMARY KEY,
            mode TEXT NOT NULL DEFAULT 'off' CHECK(mode IN ('off', 'shadow', 'active')),
            version INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS group_profiles (
            chat_id TEXT PRIMARY KEY REFERENCES chats(chat_id) ON DELETE CASCADE,
            telegram_group_id TEXT NOT NULL,
            migrated_from TEXT UNIQUE REFERENCES chats(chat_id) ON DELETE SET NULL,
            member_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS group_topics (
            chat_id TEXT NOT NULL REFERENCES group_profiles(chat_id) ON DELETE CASCADE,
            topic_id TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (chat_id, topic_id)
        );
    """)
    # All historical records belong to the legacy (private/test) path.
    add_columns(conn, "group_profiles", group_class="TEXT NOT NULL DEFAULT 'unknown'",
                sync_offset="INTEGER NOT NULL DEFAULT 0",
                sync_started="REAL", sync_due="REAL NOT NULL DEFAULT 0",
                roster_complete="INTEGER NOT NULL DEFAULT 0")
    add_columns(conn, "users", actor_kind="TEXT NOT NULL DEFAULT 'user'")
    add_columns(conn, "chat_members", member_kind="TEXT NOT NULL DEFAULT 'user'",
                member_status="TEXT NOT NULL DEFAULT 'member'", public_name="TEXT",
                observed_via="TEXT", roster_seen="REAL", first_seen="REAL", last_seen="REAL")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_members_user ON chat_members(user_id, chat_id)")
    add_columns(conn, "group_access", options="TEXT NOT NULL DEFAULT '{}'", auto_first_message="TEXT",
                removed_at="REAL", removed_mode="TEXT CHECK(removed_mode IN ('off','shadow','active'))")
    # Old clients serialized the previous finite presets indistinguishably from manual
    # caps. Reset both exactly once on upgrade; never reset new explicit limits on boot.
    conn.execute("CREATE TABLE IF NOT EXISTS group_policy_migrations (name TEXT PRIMARY KEY)")
    if conn.execute("INSERT OR IGNORE INTO group_policy_migrations VALUES('optional_caps_v1')").rowcount:
        import json
        from core.groups.policy import GroupOptions

        for chat, mode, raw in conn.execute("SELECT chat_id,mode,options FROM group_access").fetchall():
            try:
                options = json.loads(raw)
                GroupOptions(mode=mode, **options)
                # Nullable operational caps are new. A previously malformed
                # null must not be interpreted as permission to operate.
                if (("sends_per_minute" in options and options["sends_per_minute"] is None)
                        or any(name != "usd" and value is None
                               for name, value in options.get("limits", {}).items())):
                    raise ValueError("Invalid legacy caps")
            except (TypeError, ValueError):
                # Preserve the malformed blob and all history for operator
                # review, but keep the failed policy disabled after migration.
                conn.execute("UPDATE group_access SET mode='off' WHERE chat_id=?", (chat,))
                continue
            conn.execute("UPDATE group_access SET options=json_remove(options,'$.limits','$.sends_per_minute')"
                         " WHERE chat_id=?", (chat,))
    add_columns(conn, "chats", chat_kind="TEXT NOT NULL DEFAULT 'private'")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_chat_kind ON chats(chat_kind, chat_id)")
    # Name rowid explicitly: portrait cursors must retain their original ordering.
    conn.execute("""
        CREATE VIEW IF NOT EXISTS private_chunks AS
        SELECT c.rowid AS rowid, c.* FROM chunks c JOIN chats h ON h.chat_id=c.chat_id
        WHERE h.chat_kind='private'
    """)


def bind_route(conn: sqlite3.Connection, route: GroupRoute) -> None:
    """Persist an enabled route without reassigning history or widening access."""
    chat, topic = route.key.ids
    if route.kind not in ("basic_group", "supergroup", "forum"):
        raise ValueError("Unsupported group")
    if (topic != "0") != (route.kind == "forum"):
        raise ValueError("Inconsistent topic")
    old = conn.execute("""
        SELECT c.chat_kind, g.telegram_group_id FROM chats c
        LEFT JOIN group_profiles g USING(chat_id) WHERE chat_id=?
    """, (chat,)).fetchone()
    if old and (old[1] != route.telegram_group_id or
                (old[0] != route.kind and {old[0], route.kind} != {"forum", "supergroup"})):
        raise ValueError("Chat identity changed")
    previous = None
    if route.upgraded_from and route.kind in ("supergroup", "forum"):
        row = conn.execute("""
            SELECT chat_id FROM group_profiles JOIN chats USING(chat_id)
            WHERE chat_kind='basic_group' AND telegram_group_id=?
        """, (route.upgraded_from,)).fetchone()
        if row:
            previous = row[0]
    conn.execute("""
        INSERT INTO chats(chat_id, chat_kind, chat_name) VALUES(?,?,?)
        ON CONFLICT(chat_id) DO UPDATE SET chat_name=excluded.chat_name,
            chat_kind=excluded.chat_kind
    """, (chat, route.kind, route.title))
    from core.db import ensure_chat_alias
    ensure_chat_alias(conn, chat)
    conn.execute("""
        INSERT INTO group_profiles(chat_id, telegram_group_id, member_count, migrated_from)
        VALUES(?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET
            member_count=CASE WHEN excluded.member_count>0 THEN excluded.member_count
                              ELSE group_profiles.member_count END,
            roster_complete=CASE WHEN excluded.member_count>0
                AND excluded.member_count!=group_profiles.member_count THEN 0
                ELSE group_profiles.roster_complete END,
            migrated_from=coalesce(group_profiles.migrated_from, excluded.migrated_from)
    """, (chat, route.telegram_group_id, route.member_count, previous))
    conn.execute("""
        INSERT INTO group_topics(chat_id, topic_id, name) VALUES(?,?,?)
        ON CONFLICT(chat_id, topic_id) DO UPDATE SET name=excluded.name
    """, (chat, topic, route.topic_name))


def group_label(conn, chat_id: str, title: str = "") -> str:
    """Display identity, not a notification route. Shadow uses only its route title."""
    from core.groups.tokens import shorten

    row = conn.execute("SELECT alias FROM chat_aliases WHERE chat_id=?", (chat_id,)).fetchone() if conn is not None else None
    return "Группа · " + (row[0] if row else shorten(title or "без названия", 100))
