import os
import json
import sqlite3
import time
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import List, Dict, Optional, Any
from config import settings
from core.relationships import MEANINGFUL_CHUNK

DB_PATH = settings.SQLITE_PATH

def get_conn():
    db_dir = os.path.dirname(DB_PATH)
    if db_dir and not os.path.exists(db_dir):
        os.makedirs(db_dir, exist_ok=True)
    
    # timeout=30 + busy_timeout: bot and Observatory write from two
    # processes — wait instead of failing with "database is locked".
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

def init_db():
    conn = get_conn()
    cur = conn.cursor()
    
    cur.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        user_id TEXT PRIMARY KEY,
        user_name TEXT,
        preferred_name TEXT,
        relationship_type TEXT DEFAULT 'auto',
        sentiment REAL DEFAULT 0.0,
        appearance_description TEXT
    );
    CREATE TABLE IF NOT EXISTS user_attitude_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id TEXT NOT NULL,
        sentiment REAL DEFAULT 0.0,
        relationship_type TEXT,
        changed_by TEXT DEFAULT 'manual',
        created_at TEXT DEFAULT (datetime('now'))
    );
    CREATE TABLE IF NOT EXISTS user_portraits (
        user_id TEXT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
        items_json TEXT NOT NULL,
        inputs_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_attitude_history_user
        ON user_attitude_history(user_id, id);
    CREATE TABLE IF NOT EXISTS chats (
        chat_id TEXT PRIMARY KEY,
        chat_name TEXT,
        created_at TEXT DEFAULT (datetime('now'))
    );
    CREATE TABLE IF NOT EXISTS bot_identity (
        key TEXT PRIMARY KEY,
        value TEXT
    );
    CREATE TABLE IF NOT EXISTS chat_aliases (
        alias TEXT PRIMARY KEY,
        chat_id TEXT NOT NULL UNIQUE
    );
    CREATE TABLE IF NOT EXISTS private_contact_boundary (
        chat_id TEXT PRIMARY KEY REFERENCES chats(chat_id) ON DELETE CASCADE,
        message_id INTEGER NOT NULL, stopped INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS chat_mutes (
        chat_id TEXT PRIMARY KEY REFERENCES chats(chat_id) ON DELETE CASCADE,
        muted_until REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS chat_members (
        chat_id TEXT,
        user_id TEXT,
        role TEXT DEFAULT 'user',
        PRIMARY KEY (chat_id, user_id),
        FOREIGN KEY(chat_id) REFERENCES chats(chat_id),
        FOREIGN KEY(user_id) REFERENCES users(user_id)
    );
    CREATE TABLE IF NOT EXISTS chunks (
        chunk_id TEXT PRIMARY KEY,
        chat_id TEXT NOT NULL,
        user_id TEXT,
        content TEXT,
        llm_full_response TEXT,
        type TEXT DEFAULT 'raw',
        faiss_id INTEGER,
        token_count INTEGER,
        time_start TEXT,
        time_end TEXT,
        FOREIGN KEY(chat_id) REFERENCES chats(chat_id)
    );
    CREATE TABLE IF NOT EXISTS memories (
        mem_id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        faiss_id INTEGER,
        type TEXT DEFAULT 'fact',
        tag TEXT,
        content TEXT,
        importance REAL DEFAULT 0.5,
        confidence_source TEXT DEFAULT 'llm_extraction',
        confidence_verified INTEGER DEFAULT 0,
        last_accessed_at TEXT,
        time TEXT DEFAULT (datetime('now')),
        source_chat_id TEXT,
        source_message_id TEXT,
        FOREIGN KEY(user_id) REFERENCES users(user_id)
    );
    CREATE TABLE IF NOT EXISTS media_logs (
        media_id TEXT PRIMARY KEY,
        chat_id TEXT,
        user_id TEXT,
        timestamp TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),
        file_path TEXT,
        vlm_description TEXT,
        FOREIGN KEY(chat_id) REFERENCES chats(chat_id),
        FOREIGN KEY(user_id) REFERENCES users(user_id)
    );
    CREATE TABLE IF NOT EXISTS pending_llm_alerts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        detail TEXT NOT NULL
    );
    """)
    from core.groups.schema import init_groups
    try:
        init_groups(conn)
        from core.groups import (archive, audience, audit, bookmarks, budget, community, dialog, episodes, exchanges,
                                 focus, forgetting, inbox, indexing, morning, notices, outbox, plans, portraits, recall,
                                 reflection, summaries)
        archive.install(conn)
        audience.install(conn)
        audit.install(conn)
        budget.install(conn)
        inbox.install(conn)
        bookmarks.install(conn)
        notices.install(conn)
        outbox.install(conn)
        focus.install(conn)
        dialog.install(conn)
        recall.install(conn)
        episodes.install(conn)
        summaries.install(conn)
        plans.install(conn)
        exchanges.install(conn)
        community.install(conn)
        reflection.install(conn)
        portraits.install(conn)
        indexing.install(conn)
        morning.install(conn)
        forgetting.install(conn)
        bookmarks.prune(conn)
        inbox.prune(conn, startup=True)
        conn.commit()
    finally:
        conn.close()
    # Lightweight migrations for multimodality (safe on existing DBs).
    _migrate_multimedia()
    _init_relationship_tracking()
    _migrate_indexes()
    _backfill_chat_aliases()
    from core.memory.message_archive import init_archive
    init_archive()
    from core.media_context import init_media
    init_media()
    print("Database initialized.")


def _migrate_multimedia():
    conn = get_conn()
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(chunks)").fetchall()}
        if "kind" not in cols:
            conn.execute("ALTER TABLE chunks ADD COLUMN kind TEXT DEFAULT 'text'")
        if "media_path" not in cols:
            conn.execute("ALTER TABLE chunks ADD COLUMN media_path TEXT")
        media_cols = {r["name"] for r in conn.execute("PRAGMA table_info(media_logs)").fetchall()}
        if "detached_at" not in media_cols:
            conn.execute("ALTER TABLE media_logs ADD COLUMN detached_at TEXT")
        conn.commit()
    except Exception as e:
        print(f"[DB migrate] multimedia columns: {e}")
    finally:
        conn.close()


def _init_relationship_tracking():
    """Install the pending queue once, without enqueueing pre-upgrade chunks."""
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                            "AND name='relationship_pending'").fetchone():
            # A legacy manual history point could have changed sentiment alone.
            # A recorded switch back to friend is evidence of an explicit pin.
            conn.execute("""
                UPDATE users SET relationship_type='auto'
                WHERE (relationship_type IS NULL OR relationship_type='friend')
                AND NOT EXISTS (
                    SELECT 1 FROM user_attitude_history h
                    WHERE h.user_id=users.user_id AND h.changed_by='manual'
                      AND h.relationship_type='friend' AND EXISTS (
                        SELECT 1 FROM user_attitude_history prev
                        WHERE prev.user_id=h.user_id AND prev.id<h.id
                          AND prev.relationship_type!='friend'))
            """)
        conn.execute("""CREATE TABLE IF NOT EXISTS relationship_pending (
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL,
            chunk_id TEXT NOT NULL REFERENCES chunks(chunk_id) ON DELETE CASCADE
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS relationship_progress (
            user_id TEXT PRIMARY KEY, assessed_day TEXT, decay_through TEXT
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_relationship_pending_chat "
                     "ON relationship_pending(chat_id, id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_chunks_sender ON chunks(user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_chunks_chat_time ON chunks(chat_id, time_start)")
        # Reinstall under the same lock so pre-group databases lose the broad trigger.
        conn.execute("DROP TRIGGER IF EXISTS enqueue_relationship_message")
        # Older stores without a foreign key may enqueue a direct incoming chunk
        # before creating its chat. It remains unreadable until the private join.
        legacy = ""
        if not any(r["table"] == "chats" for r in conn.execute("PRAGMA foreign_key_list(chunks)")):
            legacy = """OR (NEW.user_id=NEW.chat_id AND
                NOT EXISTS (SELECT 1 FROM chats WHERE chat_id=NEW.chat_id))"""
        conn.execute(f"""CREATE TRIGGER enqueue_relationship_message
            AFTER INSERT ON chunks WHEN NEW.chat_id!=coalesce((
                SELECT value FROM bot_identity WHERE key='telegram_user_id'), '')
            AND (EXISTS (SELECT 1 FROM chats WHERE chat_id=NEW.chat_id AND chat_kind='private') {legacy})
            AND EXISTS (SELECT 1 FROM chunks WHERE chunk_id=NEW.chunk_id AND {MEANINGFUL_CHUNK})
            AND (NEW.chat_id=NEW.user_id OR NEW.user_id=(
                SELECT value FROM bot_identity WHERE key='telegram_user_id'))
            BEGIN
                INSERT INTO relationship_pending(chat_id, chunk_id)
                VALUES (NEW.chat_id, NEW.chunk_id);
            END""")
        conn.commit()
    finally:
        conn.close()


def _migrate_indexes():
    """Enforce unique memory vector IDs, including on legacy databases."""
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_user ON memories(user_id)")
        indexes = {r["name"]: r["unique"] for r in conn.execute("PRAGMA index_list(memories)")}
        if not indexes.get("idx_memories_faiss"):
            # A shared vector could belong to any of the rows. Re-embed all
            # affected facts through the existing NULL queue.
            conn.execute("""
                UPDATE memories SET faiss_id=NULL WHERE faiss_id IN (
                    SELECT faiss_id FROM memories WHERE faiss_id IS NOT NULL
                    GROUP BY faiss_id HAVING COUNT(*) > 1)
            """)
            conn.execute("DROP INDEX IF EXISTS idx_memories_faiss")
            conn.execute("CREATE UNIQUE INDEX idx_memories_faiss ON memories(faiss_id)")
        try:
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_chunks_faiss ON chunks(faiss_id)")
        except sqlite3.IntegrityError:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_chunks_faiss ON chunks(faiss_id)")
        conn.commit()
    finally:
        conn.close()

def ensure_user_exists(user_id: str, user_name: str = None) -> bool:
    """Create a ``users`` row if missing.

    Returns True only when this call actually inserted the row. Sleep staging
    uses that to roll back users created solely by a rejected fact extraction,
    without touching profiles that existed before the session.
    """
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT user_id FROM users WHERE user_id=?", (user_id,))
        if cur.fetchone():
            return False
        cur.execute(
            "INSERT INTO users (user_id, user_name, relationship_type) VALUES (?, ?, 'auto')",
            (user_id, user_name)
        )
        conn.commit()
        return True
    finally:
        conn.close()


def set_bot_user_id(user_id: str) -> None:
    """Persist the logged-in Telegram account id (Mila's own sender id)."""
    user_id = str(user_id or "").strip()
    if not user_id:
        return
    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO bot_identity (key, value) VALUES ('telegram_user_id', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (user_id,),
        )
        conn.commit()
    finally:
        conn.close()


def get_bot_user_id() -> Optional[str]:
    """Mila's own Telegram id, or a best-effort fallback before first restart.

    The authoritative value is written by ``core.bot`` after ``getMe()``.
    ``bot_identity`` is new, so an old DB may not have it yet; the fallback
    picks the sender that appears in at least two different chats and is never
    a private chat id. That is enough to hide Mila's own card from the Users
    API until the bot restarts and stores the exact id.
    """
    conn = get_conn()
    try:
        try:
            row = conn.execute(
                "SELECT value FROM bot_identity WHERE key='telegram_user_id'"
            ).fetchone()
        except Exception:
            row = None
        if row and row["value"]:
            return str(row["value"])
        try:
            row = conn.execute(
                "SELECT user_id FROM private_chunks "
                "WHERE user_id IS NOT NULL AND user_id != '' AND user_id != chat_id "
                "GROUP BY user_id HAVING COUNT(DISTINCT chat_id) >= 2 "
                "ORDER BY COUNT(DISTINCT chat_id) DESC, COUNT(*) DESC LIMIT 1"
            ).fetchone()
        except Exception:
            row = None
        return str(row["user_id"]) if row else None
    finally:
        conn.close()

def ensure_chat_exists(chat_id: str, chat_name: str = None):
    conn = get_conn()
    try:
        name = (chat_name or "").strip()
        useful_name = bool(name and name not in ("Unknown", "Личный чат"))
        conn.execute(
            "INSERT INTO chats (chat_id, chat_name) VALUES (?, ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET chat_name=CASE "
            "WHEN ? THEN excluded.chat_name ELSE chats.chat_name END",
            (chat_id, name or None, useful_name),
        )
        conn.commit()
    finally:
        conn.close()
    get_chat_alias(chat_id)


def _backfill_chat_aliases():
    """Assign aliases to old chats without changing their IDs or history."""
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT c.chat_id FROM chats c LEFT JOIN chat_aliases a ON a.chat_id=c.chat_id "
            "WHERE a.alias IS NULL ORDER BY c.created_at, c.chat_id"
        ).fetchall()
    finally:
        conn.close()
    for row in rows:
        get_chat_alias(row["chat_id"])


def normalize_chat_alias(value: str) -> str:
    """Normalize a name or alias without losing non-Latin letters."""
    value = unicodedata.normalize("NFKC", str(value or "")).strip().lstrip("@").casefold()
    parts = []
    separator = False
    for char in value:
        category = unicodedata.category(char)
        if category[0] in ("L", "N") or (category[0] == "M" and parts and not separator):
            if separator and parts:
                parts.append("-")
            parts.append(char)
            separator = False
        else:
            separator = True
    return "".join(parts).strip("-")


def get_chat_alias(chat_id: str) -> Optional[str]:
    """Return or atomically allocate a permanent alias for an existing chat.

    Alias rows are intentionally retained if a chat is removed: an old alias
    must never be reassigned to somebody else.
    """
    conn = get_conn()
    try:
        existing = conn.execute(
            "SELECT a.alias FROM chat_aliases a JOIN chats c ON c.chat_id=a.chat_id "
            "WHERE c.chat_id=?", (str(chat_id),),
        ).fetchone()
        if existing:
            return existing["alias"]
        conn.execute("BEGIN IMMEDIATE")
        alias = ensure_chat_alias(conn, chat_id)
        conn.commit()
        return alias
    finally:
        conn.close()


def ensure_chat_alias(conn, chat_id: str) -> Optional[str]:
    """Allocate within the caller's write transaction, without committing it."""
    row = conn.execute(
        "SELECT c.chat_name, a.alias FROM chats c "
        "LEFT JOIN chat_aliases a ON a.chat_id=c.chat_id WHERE c.chat_id=?",
        (str(chat_id),),
    ).fetchone()
    if not row:
        return None
    if row["alias"]:
        return row["alias"]
    name = row["chat_name"] or ""
    if name in ("Unknown", "Личный чат"):
        name = ""
    base = normalize_chat_alias(name)[:32].strip("-") or "чат"
    if base.isdecimal():
        base = f"чат-{base}"
    alias = base
    suffix = 2
    while conn.execute("SELECT 1 FROM chat_aliases WHERE alias=?", (alias,)).fetchone():
        alias = f"{base}-{suffix}"
        suffix += 1
    conn.execute("INSERT INTO chat_aliases (alias, chat_id) VALUES (?, ?)",
                 (alias, str(chat_id)))
    return alias


def is_group_chat(chat_id: str) -> bool:
    """Check persisted chat identity without inferring it from a numeric ID."""
    conn = get_conn()
    try:
        # A standalone executor can run before initialisation. No registered group then exists.
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='chats'").fetchone():
            return False
        return bool(conn.execute(
            "SELECT 1 FROM chats WHERE chat_id=? AND chat_kind!='private'", (chat_id,),
        ).fetchone())
    finally:
        conn.close()


def resolve_chat_alias(value: str) -> Optional[str]:
    """Resolve private tool targets. Group grants are scoped to a single turn."""
    raw = str(value or "").strip()
    alias = normalize_chat_alias(raw)
    if not alias:
        return None
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT c.chat_id FROM chat_aliases a JOIN chats c ON c.chat_id=a.chat_id "
            "WHERE a.alias=? AND c.chat_kind='private'", (alias,),
        ).fetchone()
        if not row and raw.lstrip("-").isdigit():
            row = conn.execute("SELECT chat_id FROM chats WHERE chat_id=? AND chat_kind='private'", (raw,)).fetchone()
        return str(row["chat_id"]) if row else None
    finally:
        conn.close()

def add_chunk(chat_id: str, user_id: str, content: str, token_count: int = 0,
              type: str = 'raw', llm_full_response: str = None, kind: str = "text",
              media_path: str = None, *, telegram_message_id: int | str | None = None,
              role: str | None = None, created_at: str | int | float | datetime | None = None,
              new_only: bool = False) -> str | None:
    """Store a conversation chunk. Empty plain text has no history entry."""
    if type == 'raw' and telegram_message_id:
        from core.memory.message_archive import record_message
        return record_message(
            chat_id, content, role=role, kind=kind, user_id=user_id,
            created_at=created_at, telegram_message_id=telegram_message_id,
            llm_full_response=llm_full_response, media_path=media_path,
            token_count=token_count, new_only=new_only,
        )
    kind = (kind or "text").strip().lower() or "text"
    content = content or ""
    if kind == "text" and not content.strip():
        return None
    chunk_id = str(uuid.uuid4())
    time_now = datetime.now(timezone.utc).isoformat()
    conn = get_conn()
    try:
        # Backward compatible: older DBs may lack kind/media_path until migrate runs.
        try:
            conn.execute(
                "INSERT INTO chunks (chunk_id, chat_id, user_id, content, llm_full_response, type, token_count, time_start, kind, media_path) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (chunk_id, chat_id, user_id, content, llm_full_response, type, token_count, time_now, kind, media_path)
            )
        except sqlite3.OperationalError:
            conn.execute(
                "INSERT INTO chunks (chunk_id, chat_id, user_id, content, llm_full_response, type, token_count, time_start) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (chunk_id, chat_id, user_id, content, llm_full_response, type, token_count, time_now)
            )
        conn.commit()
        return chunk_id
    finally:
        conn.close()

def get_recent_chunks(chat_id: str, limit: int = 30) -> list[dict]:
    """Returns the most recent N messages in the chat in chronological order (old -> new)."""
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT c.chunk_id, c.user_id, c.content, c.llm_full_response, c.type, c.time_start, coalesce(s.revision,0) AS source_revision "
            "FROM private_chunks c LEFT JOIN private_original_state s USING(chunk_id) WHERE c.chat_id=? "
            "ORDER BY c.time_start ASC LIMIT ? OFFSET (SELECT MAX(0, COUNT(*)-?) FROM private_chunks WHERE chat_id=?)",
            (chat_id, limit, limit, chat_id)
        )
        rows = [dict(row) for row in cur.fetchall()]
        from core.memory import source_trace
        source_trace.remember((r["chunk_id"], chat_id, r.pop("source_revision")) for r in rows)
        # Preserve the old shape for callers outside an active private trace.
        for row in rows:
            row.pop("source_revision", None)
        return rows
    finally:
        conn.close()

def record_attitude(conn, user_id: str, sentiment: float, relationship_type: str,
                    changed_by: str) -> None:
    """Append a history point inside the transaction that updates the profile."""
    conn.execute(
        "INSERT INTO user_attitude_history "
        "(user_id, sentiment, relationship_type, changed_by, created_at) VALUES (?, ?, ?, ?, ?)",
        (user_id, sentiment, relationship_type, changed_by, datetime.now(timezone.utc).isoformat()),
    )


def get_user_info(user_id: str) -> dict:
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM users WHERE user_id=?", (user_id,))
        row = cur.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_user_display_name(user_id: str) -> str:
    """Display name for prompts: preferred_name > user_name > short id."""
    info = get_user_info(user_id)
    if not info:
        return f"user {str(user_id)[:8]}"
    return info.get("preferred_name") or info.get("user_name") or f"user {str(user_id)[:8]}"


def get_chat_display_name(chat_id: str) -> str:
    """Return a chat's display name without exposing an ID as a fallback."""
    conn = get_conn()
    try:
        row = conn.execute("SELECT chat_name FROM chats WHERE chat_id=?", (str(chat_id),)).fetchone()
        return (row["chat_name"] if row else None) or "Без имени"
    finally:
        conn.close()


def log_media(chat_id: str, user_id: str, file_path: str, description: str = ""):
    """Record a media file in media_logs (best-effort)."""
    import uuid as _uuid
    media_id = str(_uuid.uuid4())
    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO media_logs (media_id, chat_id, user_id, file_path, vlm_description, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (media_id, chat_id, user_id, file_path, description, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
        return media_id
    except Exception:
        return None
    finally:
        conn.close()


def get_recent_media(chat_id: str, kinds: list[str] | tuple[str, ...] = ("photo", "voice"),
                     limit: int = 5) -> list[dict]:
    """Return recent chunks with media files for a chat, newest last.

    Used to re-attach recent photos/audios to history so the model still
    sees them a few turns later (not only when they are the last message).
    Skips rows whose file no longer exists on disk.
    """
    if not kinds:
        return []
    conn = get_conn()
    try:
        try:
            placeholders = ",".join("?" for _ in kinds)
            cur = conn.cursor()
            cur.execute(
                f"SELECT chunk_id, user_id, content, kind, media_path, time_start "
                f"FROM private_chunks WHERE chat_id=? AND kind IN ({placeholders}) "
                f"AND media_path IS NOT NULL AND media_path != '' "
                f"ORDER BY time_start DESC LIMIT ?",
                (chat_id, *kinds, limit * 3),
            )
            rows = [dict(r) for r in cur.fetchall()]
        except sqlite3.OperationalError:
            return []
        import os as _os
        out = []
        for r in rows:
            p = r.get("media_path") or ""
            if p and _os.path.isfile(p):
                out.append(r)
            if len(out) >= limit:
                break
        out.reverse()  # chronological
        return out
    finally:
        conn.close()


def detach_media_by_chunk_ids(chunk_ids: list[str]) -> list[str]:
    """Clear media_path for given chunks, return detached file paths.

    Used by sleep summarization: bytes of summarized-away photos/audios
    are dropped so get_recent_media no longer re-attaches them to later
    turns. Text placeholders and summaries stay untouched; the caller
    deletes the returned files from disk (including converted twins).
    """
    ids = [c for c in (chunk_ids or []) if c]
    if not ids:
        return []
    conn = get_conn()
    try:
        try:
            placeholders = ",".join("?" for _ in ids)
            cur = conn.cursor()
            cur.execute(
                f"SELECT chunk_id, media_path FROM chunks "
                f"WHERE chunk_id IN ({placeholders}) "
                f"AND media_path IS NOT NULL AND media_path != ''",
                ids,
            )
            rows = [dict(r) for r in cur.fetchall()]
            if not rows:
                return []
            paths = [r.get("media_path") for r in rows if r.get("media_path")]
            found_ids = [r["chunk_id"] for r in rows]
            ph2 = ",".join("?" for _ in found_ids)
            conn.execute(
                f"UPDATE chunks SET media_path=NULL WHERE chunk_id IN ({ph2})",
                found_ids,
            )
            # media_logs pointed at the same files; clear those references too
            # so the panel/logs don't keep dead paths (M12).
            try:
                now = datetime.now(timezone.utc).isoformat()
                ph3 = ",".join("?" for _ in paths)
                conn.execute(
                    f"UPDATE media_logs SET file_path=NULL, detached_at=? "
                    f"WHERE file_path IN ({ph3})",
                    (now, *paths),
                )
            except sqlite3.OperationalError:
                # Older DB without detached_at: still clear the path.
                try:
                    ph3 = ",".join("?" for _ in paths)
                    conn.execute(
                        f"UPDATE media_logs SET file_path=NULL "
                        f"WHERE file_path IN ({ph3})", paths)
                except sqlite3.OperationalError:
                    pass
            conn.commit()
            return paths
        except sqlite3.OperationalError:
            return []
    finally:
        conn.close()

def get_media_paths_for_chunks(chunk_ids: list[str]) -> list[dict]:
    """Rows ``{chunk_id, media_path}`` for the given chunks (rollback snapshot)."""
    ids = [c for c in (chunk_ids or []) if c]
    if not ids:
        return []
    conn = get_conn()
    try:
        try:
            placeholders = ",".join("?" for _ in ids)
            rows = conn.execute(
                f"SELECT chunk_id, media_path FROM chunks "
                f"WHERE chunk_id IN ({placeholders}) "
                f"AND media_path IS NOT NULL AND media_path != ''",
                ids,
            ).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.OperationalError:
            return []
    finally:
        conn.close()


def get_media_log_rows_for_paths(paths: list[str]) -> list[dict]:
    """``media_logs`` rows pointing at these files (rollback snapshot)."""
    files = [p for p in (paths or []) if p]
    if not files:
        return []
    conn = get_conn()
    try:
        try:
            placeholders = ",".join("?" for _ in files)
            rows = conn.execute(
                f"SELECT media_id, file_path FROM media_logs "
                f"WHERE file_path IN ({placeholders})",
                files,
            ).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.OperationalError:
            return []
    finally:
        conn.close()


def restore_detached_media(chunk_media: list[dict], media_log_rows: list[dict]) -> int:
    """Undo ``detach_media_by_chunk_ids``: put ``chunks``/``media_logs`` refs back.

    Only fills values that are currently empty, so a repeated rollback (or a
    snapshot that was staged but never applied) is harmless. Returns the number
    of restored references.
    """
    restored = 0
    conn = get_conn()
    try:
        try:
            for row in chunk_media or []:
                chunk_id = row.get("chunk_id")
                media_path = row.get("media_path")
                if not chunk_id or not media_path:
                    continue
                cur = conn.execute(
                    "UPDATE chunks SET media_path=? WHERE chunk_id=? "
                    "AND (media_path IS NULL OR media_path='')",
                    (media_path, chunk_id),
                )
                restored += cur.rowcount or 0
            for row in media_log_rows or []:
                media_id = row.get("media_id")
                file_path = row.get("file_path")
                if not media_id or not file_path:
                    continue
                try:
                    cur = conn.execute(
                        "UPDATE media_logs SET file_path=?, detached_at=NULL "
                        "WHERE media_id=? AND file_path IS NULL",
                        (file_path, media_id),
                    )
                except sqlite3.OperationalError:
                    cur = conn.execute(
                        "UPDATE media_logs SET file_path=? "
                        "WHERE media_id=? AND file_path IS NULL",
                        (file_path, media_id),
                    )
                restored += cur.rowcount or 0
            conn.commit()
            return restored
        except sqlite3.OperationalError as e:
            print(f"[DB] media restore failed: {e}")
            return restored
    finally:
        conn.close()

def update_user_name(user_id: str, user_name: str):
    conn = get_conn()
    try:
        conn.execute("UPDATE users SET user_name=? WHERE user_id=?", (user_name, user_id))
        conn.commit()
    finally:
        conn.close()

def _memory_key(content: str | None) -> str:
    return " ".join((content or "").split()).casefold()


def add_memory(user_id: str, content: str, importance: float = 0.5, tags: list[str] = None,
               source_chat_id: str = None, source_message_id: str = None,
               faiss_id: int = None, mem_id: str = None) -> str:
    """Store a fact without embedding it and return its new or existing ID."""
    actual_id, _ = get_or_create_memory(
        user_id, content, importance, tags, source_chat_id, source_message_id, faiss_id, mem_id)
    return actual_id


def get_or_create_memory(user_id: str, content: str, importance: float = 0.5,
                         tags: list[str] | None = None, source_chat_id: str | None = None,
                         source_message_id: str | None = None, faiss_id: int | None = None,
                         mem_id: str | None = None, memory_type: str = "fact") -> tuple[str, bool]:
    """Return (mem_id, created) atomically, accepting a pre-staged ID for a new fact."""
    key = _memory_key(content)
    if not key:
        raise ValueError("memory content must not be empty")
    staged = mem_id is not None
    mem_id = mem_id or str(uuid.uuid4())
    time_now = datetime.now(timezone.utc).isoformat()
    tags_json = json.dumps(tags) if tags else '[]'
    conn = get_conn()
    try:
        # Compare the current text so edits and pre-upgrade rows use the same
        # Unicode rules. Serialize lookup + insert across both processes.
        conn.create_function("memory_key", 1, _memory_key, deterministic=True)
        conn.execute("BEGIN IMMEDIATE")
        # A fresh manually confirmed test fact must never resolve to a legacy
        # row linked to a real chat/message. Preserve the old row and insert a
        # clean one if no independently confirmed test fact exists yet.
        origin_scope = (
            f" AND {TEST_FACT_ORIGIN}"
            if is_test_user_id(user_id) and not source_chat_id and not source_message_id
            else ""
        )
        existing = conn.execute(
            "SELECT mem_id,private_origin FROM memories WHERE user_id=? AND memory_key(content)=? "
            "AND fact_status='current' AND (private_origin=1 OR ?=0)"
            + origin_scope + " ORDER BY private_origin DESC,rowid LIMIT 1",
            (user_id, key, staged),
        ).fetchone()
        if existing:
            if not existing["private_origin"]:
                # An exact independent private confirmation does not alter group evidence.
                conn.execute("UPDATE memories SET private_origin=1,source_chat_id=?,source_message_id=? "
                             "WHERE mem_id=?", (source_chat_id, source_message_id, existing["mem_id"]))
                conn.commit()
            return existing["mem_id"], False
        conn.execute(
            "INSERT INTO memories (mem_id, user_id, content, importance, tag, time, "
            "source_chat_id, source_message_id, faiss_id, type) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (mem_id, user_id, content.strip(), importance, tags_json, time_now,
             source_chat_id, source_message_id, faiss_id, memory_type),
        )
        conn.commit()
        return mem_id, True
    finally:
        conn.close()


def delete_memory(mem_id: str) -> tuple[bool, int | None]:
    """Delete one fact and return whether it existed and its last vector ID."""
    conn = get_conn()
    try:
        from core.groups.corrections import detach_private
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM private_memories WHERE mem_id=?", (mem_id,)).fetchone():
            return False, None
        detach_private(conn, mem_id)
        cur = conn.execute("DELETE FROM memories WHERE mem_id=? RETURNING faiss_id", (mem_id,))
        row = cur.fetchone()
        conn.commit()
        return cur.rowcount == 1, row["faiss_id"] if row else None
    finally:
        conn.close()


def get_memory(mem_id: str) -> dict | None:
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM memories WHERE mem_id=?", (mem_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_fact_rows(conn, user_id: str | None = None) -> list[dict]:
    """Read facts in a stable order, including legacy rows without a type."""
    sql = (
        "SELECT mem_id, user_id, content, importance, time FROM private_memories "
        "WHERE (type='fact' OR type IS NULL)"
    )
    params = ()
    if user_id is not None:
        sql += " AND user_id=?"
        params = (user_id,)
    return [dict(row) for row in conn.execute(sql + " ORDER BY user_id, rowid", params)]


def get_chunk(chunk_id: str) -> dict | None:
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM private_chunks WHERE chunk_id=?", (chunk_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def update_memory_faiss_id(mem_id: str, faiss_id: int | None) -> None:
    conn = get_conn()
    try:
        conn.execute(
            "UPDATE memories SET faiss_id=? WHERE mem_id=?", (faiss_id, mem_id))
        conn.commit()
    finally:
        conn.close()


def update_chunk_faiss_id(chunk_id: str, faiss_id: int | None, *, expected_content: str | None=None) -> bool:
    conn = get_conn()
    try:
        changed = conn.execute("UPDATE chunks SET faiss_id=? WHERE chunk_id=? "
                               "AND (? IS NULL OR content=?)",
                               (faiss_id,chunk_id,expected_content,expected_content)).rowcount
        conn.commit()
        return changed == 1
    finally:
        conn.close()


def set_memory_faiss_ids(mapping: dict[str, int | None]) -> None:
    if not mapping:
        return
    conn = get_conn()
    try:
        conn.executemany(
            "UPDATE memories SET faiss_id=? WHERE mem_id=?",
            [(fid, mem_id) for mem_id, fid in mapping.items()],
        )
        conn.commit()
    finally:
        conn.close()


def _max_faiss_id(table: str) -> int:
    conn = get_conn()
    try:
        row = conn.execute(
            f"SELECT COALESCE(MAX(faiss_id), 0) AS max_id FROM {table}").fetchone()
        return int(row["max_id"] or 0)
    finally:
        conn.close()


def max_memory_faiss_id() -> int:
    return _max_faiss_id("memories")


def max_chunk_faiss_id() -> int:
    return _max_faiss_id("chunks")


def get_indexable_memories() -> list[dict]:
    """All non-empty memories; used by full FAISS rebuild."""
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT mem_id, content, faiss_id FROM private_memories "
            "WHERE content IS NOT NULL AND TRIM(content) != ''"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_pending_memories(limit: int = 500) -> list[dict]:
    """Memories without a FAISS id — the reindex queue."""
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT mem_id, content FROM private_memories "
            "WHERE faiss_id IS NULL AND content IS NOT NULL AND TRIM(content) != '' "
            "ORDER BY time ASC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_pending_chunks(limit: int = 500) -> list[dict]:
    """Text chunks without a FAISS id — the chunk reindex queue."""
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT chunk_id, content FROM private_chunks "
            "WHERE faiss_id IS NULL AND content IS NOT NULL AND TRIM(content) != '' "
            "AND COALESCE(kind, 'text') != 'silence' "
            "ORDER BY time_start ASC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def count_indexable_memories() -> int:
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM private_memories "
            "WHERE content IS NOT NULL AND TRIM(content) != ''").fetchone()
        return int(row["cnt"] or 0)
    finally:
        conn.close()


def count_pending_memories() -> int:
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM private_memories "
            "WHERE faiss_id IS NULL AND content IS NOT NULL AND TRIM(content) != ''"
        ).fetchone()
        return int(row["cnt"] or 0)
    finally:
        conn.close()


def get_all_memory_faiss_ids() -> set[int]:
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT faiss_id FROM memories WHERE faiss_id IS NOT NULL").fetchall()
        return {int(r["faiss_id"]) for r in rows}
    finally:
        conn.close()


def get_all_chunk_faiss_ids() -> set[int]:
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT faiss_id FROM private_chunks WHERE faiss_id IS NOT NULL").fetchall()
        return {int(r["faiss_id"]) for r in rows}
    finally:
        conn.close()


def get_indexable_chunks() -> list[dict]:
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT chunk_id, content, faiss_id FROM private_chunks "
            "WHERE content IS NOT NULL AND TRIM(content) != '' "
            "AND COALESCE(kind, 'text') != 'silence'"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def set_chunk_faiss_ids(mapping: dict[str, int | None]) -> None:
    if not mapping:
        return
    conn = get_conn()
    try:
        conn.executemany(
            "UPDATE chunks SET faiss_id=? WHERE chunk_id=?",
            [(fid, chunk_id) for chunk_id, fid in mapping.items()],
        )
        conn.commit()
    finally:
        conn.close()


def count_indexable_chunks() -> int:
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM private_chunks "
            "WHERE content IS NOT NULL AND TRIM(content) != '' "
            "AND COALESCE(kind, 'text') != 'silence'").fetchone()
        return int(row["cnt"] or 0)
    finally:
        conn.close()


def clear_chunk_faiss_ids(chunk_ids: list[str]) -> None:
    if not chunk_ids:
        return
    conn = get_conn()
    try:
        conn.executemany(
            "UPDATE chunks SET faiss_id=NULL WHERE chunk_id=?",
            [(c,) for c in chunk_ids],
        )
        conn.commit()
    finally:
        conn.close()


def clear_memory_faiss_ids(mem_ids: list[str]) -> None:
    if not mem_ids:
        return
    conn = get_conn()
    try:
        conn.executemany(
            "UPDATE memories SET faiss_id=NULL WHERE mem_id=?",
            [(m,) for m in mem_ids],
        )
        conn.commit()
    finally:
        conn.close()


def get_chunks_by_faiss_ids(faiss_ids: list[int]) -> list[dict]:
    if not faiss_ids:
        return []
    conn = get_conn()
    try:
        placeholders = ",".join("?" for _ in faiss_ids)
        rows = conn.execute(
            f"SELECT chunk_id, faiss_id FROM private_chunks WHERE faiss_id IN ({placeholders})",
            faiss_ids,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_memories_by_faiss_ids(faiss_ids: list[int]) -> list[dict]:
    if not faiss_ids:
        return []
    conn = get_conn()
    try:
        placeholders = ",".join("?" for _ in faiss_ids)
        rows = conn.execute(
            f"SELECT mem_id, faiss_id FROM memories WHERE faiss_id IN ({placeholders})",
            faiss_ids,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


_MEMORY_SEARCH_ROWS = """
    SELECT memories.*,
           COALESCE(NULLIF(users.preferred_name, ''), users.user_name) AS user_name,
           chats.chat_name AS source_chat_name,
           chat_aliases.alias AS source_chat_alias
    FROM private_memories memories
    LEFT JOIN users ON users.user_id = memories.user_id
    LEFT JOIN chats ON chats.chat_id = memories.source_chat_id
    LEFT JOIN chat_aliases ON chat_aliases.chat_id = memories.source_chat_id
"""
_LIVE_MEMORY_SCOPE = (
    "(memories.user_id IS NULL OR "
    "(memories.user_id != 'test-user' AND memories.user_id NOT GLOB 'test-user:*'))"
)


def is_test_user_id(user_id: str | None) -> bool:
    return user_id == "test-user" or str(user_id or "").startswith("test-user:")


# A manually inserted synthetic fact must not refer back to a real conversation.
# Applies before ranking/LIMIT: even source metadata must not reach Test Chat.
TEST_FACT_ORIGIN = "COALESCE(source_chat_id, '') = '' AND COALESCE(source_message_id, '') = ''"


def _per_user_fact_scope(user_id: str) -> str:
    return "memories.user_id=?" + (f" AND {TEST_FACT_ORIGIN}" if is_test_user_id(user_id) else "")


def search_memories_like(user_id: str | None, query: str,
                        limit: int = 5, *, shared: bool = False) -> list[dict]:
    """Keyword fallback when embeddings/FAISS are unavailable (M9)."""
    query = (query or "").strip()
    if not query:
        return []
    import re
    words = [w for w in re.split(r"[^\w]+", query, flags=re.UNICODE) if len(w) >= 3]
    if not words:
        words = [query]
    clauses = " OR ".join("content LIKE ?" for _ in words)
    if shared:
        scope_sql = _LIVE_MEMORY_SCOPE
        params: list = []
    elif user_id is not None:
        scope_sql = _per_user_fact_scope(user_id)
        params = [str(user_id)]
    else:
        scope_sql = "memories.user_id IS NULL"
        params = []
    params.extend(f"%{w}%" for w in words)
    conn = get_conn()
    try:
        rows = conn.execute(
            f"{_MEMORY_SEARCH_ROWS} WHERE ({scope_sql}) AND ({clauses}) "
            f"ORDER BY importance DESC, time DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()

def search_memories_by_ids(mem_ids: list[str]) -> list[dict]:
    if not mem_ids:
        return []
    conn = get_conn()
    try:
        placeholders = ','.join('?' for _ in mem_ids)
        cur = conn.cursor()
        cur.execute(f"SELECT * FROM private_memories WHERE mem_id IN ({placeholders})", mem_ids)
        rows = cur.fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()

def search_memories_by_faiss_ids(faiss_ids: list[int], user_id: str | None = None,
                                *, shared: bool = False) -> list[dict]:
    """Load FAISS hits with source metadata and optional live or per-user scope."""
    if not faiss_ids:
        return []
    conn = get_conn()
    try:
        placeholders = ','.join('?' for _ in faiss_ids)
        scope = ""
        params = list(faiss_ids)
        if user_id is not None:
            scope = " AND " + _per_user_fact_scope(user_id)
            params.append(str(user_id))
        elif shared:
            scope = f" AND {_LIVE_MEMORY_SCOPE}"
        rows = conn.execute(
            f"{_MEMORY_SEARCH_ROWS} WHERE memories.faiss_id IN ({placeholders}){scope}",
            params,
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()

def update_memory_access(mem_ids: list[str]):
    now = datetime.now(timezone.utc).isoformat()
    conn = get_conn()
    try:
        conn.executemany("UPDATE memories SET last_accessed_at=? WHERE mem_id=?", [(now, mid) for mid in mem_ids])
        conn.commit()
    finally:
        conn.close()


def get_all_chat_ids_from_chunks() -> list[str]:
    """Get all distinct chat IDs from chunks table."""
    conn = get_conn()
    try:
        cur = conn.execute("SELECT DISTINCT chat_id FROM private_chunks")
        return [r["chat_id"] for r in cur.fetchall()]
    finally:
        conn.close()


def is_private_recipient(chat_id: str) -> bool:
    """Positive recipient grant: a missing, removed or reclassified peer cannot receive."""
    conn = get_conn()
    try:
        return bool(conn.execute("SELECT 1 FROM chats WHERE chat_id=? AND chat_kind='private'",
                                 (str(chat_id),)).fetchone())
    finally:
        conn.close()


def get_available_chats() -> list[dict]:
    """Return only eligible private routing targets, including empty chats."""
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT c.chat_id, c.chat_name, a.alias FROM chats c "
            "JOIN chat_aliases a ON a.chat_id=c.chat_id "
            "LEFT JOIN chat_mutes m ON m.chat_id=c.chat_id AND m.muted_until>? "
            "WHERE m.chat_id IS NULL AND c.chat_kind='private' AND NOT EXISTS "
            "(SELECT 1 FROM private_contact_boundary b WHERE b.chat_id=c.chat_id AND b.stopped=1) "
            "AND NOT EXISTS (SELECT 1 FROM users u WHERE u.user_id=c.chat_id AND u.relationship_type='blocked') "
            "ORDER BY a.alias",
            (time.time(),),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_chat_mute_until(chat_id: str) -> float | None:
    """Return the active mute deadline as a Unix timestamp, if any."""
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT muted_until FROM chat_mutes WHERE chat_id=? AND muted_until>?",
            (chat_id, time.time()),
        ).fetchone()
        return row["muted_until"] if row else None
    finally:
        conn.close()


def get_chat_peer_id(chat_id: str, my_user_id: str | None = None) -> str | None:
    """Find the most recent known sender in a private chat, excluding Mila."""
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT user_id FROM private_chunks WHERE chat_id=? AND user_id IS NOT NULL "
            "AND user_id != ? AND content != '' ORDER BY time_start DESC LIMIT 1",
            (str(chat_id), str(my_user_id or "")),
        ).fetchone()
        return str(row["user_id"]) if row else None
    finally:
        conn.close()


def get_chats_by_last_activity(limit: int = 20) -> list[dict]:
    """Unmuted chats sorted by last activity, oldest first (for proactive).

    Returns [{chat_id, chat_name, last_at, count}] ordered ASC by last_at,
    i.e. stale chats in the middle of context, fresh ones at the bottom.
    No message truncation happens here — only chat-level limiting.
    """
    conn = get_conn()
    try:
        cur = conn.execute(
            "SELECT c.chat_id, MAX(c.time_start) AS last_at, COUNT(*) AS cnt "
            "FROM private_chunks c LEFT JOIN chat_mutes m ON m.chat_id=c.chat_id AND m.muted_until>? "
            "WHERE m.chat_id IS NULL AND NOT EXISTS (SELECT 1 FROM private_contact_boundary b "
            "WHERE b.chat_id=c.chat_id AND b.stopped=1) "
            "AND NOT EXISTS (SELECT 1 FROM users u WHERE u.user_id=c.chat_id AND u.relationship_type='blocked') "
            "GROUP BY c.chat_id ORDER BY last_at ASC",
            (time.time(),),
        )
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()
    # Keep only the freshest `limit` chats when there are too many,
    # preserving old->new order.
    if limit and len(rows) > limit:
        rows = rows[-limit:]
    out = []
    for r in rows:
        chat_id = str(r.get("chat_id") or "")
        if not chat_id:
            continue
        name = ""
        try:
            conn2 = get_conn()
            try:
                cur2 = conn2.execute(
                    "SELECT chat_name FROM chats WHERE chat_id=?", (chat_id,))
                row2 = cur2.fetchone()
                if row2 and row2["chat_name"]:
                    name = row2["chat_name"]
            finally:
                conn2.close()
        except Exception:
            name = ""
        if not name:
            try:
                user = get_user_info(chat_id) or {}
                name = user.get("preferred_name") or user.get("user_name") or "Без имени"
            except Exception:
                name = "Без имени"
        out.append({
            "chat_id": chat_id,
            "chat_name": name or "Без имени",
            "last_at": r.get("last_at") or "",
            "count": int(r.get("cnt") or 0),
        })
    return out


def get_global_last_activity() -> str | None:
    """Newest chunks.time_start across unmuted chats (any side)."""
    conn = get_conn()
    try:
        cur = conn.execute(
            "SELECT MAX(c.time_start) AS last_at FROM private_chunks c "
            "LEFT JOIN chat_mutes m ON m.chat_id=c.chat_id AND m.muted_until>? "
            "WHERE m.chat_id IS NULL", (time.time(),),
        )
        row = cur.fetchone()
        return row["last_at"] if row else None
    finally:
        conn.close()
