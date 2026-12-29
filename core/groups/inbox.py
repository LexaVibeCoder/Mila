"""Bounded temporary timeline. All mutations run inside the caller's short transaction."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import asdict, dataclass, replace

from core.events import ConversationKey, GroupEvent


@dataclass(frozen=True, slots=True)
class Retention:
    """Per-topic and aggregate caps include held messages."""

    topic: int = 200
    group: int = 2000
    seconds: int = 6 * 3600
    receipts: int = 4000
    receipt_seconds: int = 24 * 3600


DEFAULTS = Retention()


def install(conn: sqlite3.Connection) -> None:
    """Install the same temporary tables in the main store and isolated shadow store."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_inbox (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT NOT NULL, topic_id TEXT NOT NULL, message_id TEXT NOT NULL,
            version INTEGER NOT NULL, received REAL NOT NULL, sent INTEGER NOT NULL,
            author_id TEXT NOT NULL, parent_id TEXT NOT NULL,
            payload TEXT NOT NULL, body TEXT, chunk_id TEXT,
            UNIQUE(chat_id, message_id)
        );
        CREATE INDEX IF NOT EXISTS idx_inbox_topic ON group_inbox(chat_id, topic_id, seq);
        CREATE INDEX IF NOT EXISTS idx_inbox_time ON group_inbox(received);
        CREATE INDEX IF NOT EXISTS idx_inbox_parent ON group_inbox(chat_id, topic_id, parent_id);
        CREATE TABLE IF NOT EXISTS group_receipts (
            chat_id TEXT NOT NULL, message_id TEXT NOT NULL, version INTEGER NOT NULL,
            deleted INTEGER NOT NULL, updated REAL NOT NULL, PRIMARY KEY(chat_id, message_id)
        );
        CREATE INDEX IF NOT EXISTS idx_receipts_time ON group_receipts(chat_id, updated);
        CREATE INDEX IF NOT EXISTS idx_receipts_expiry ON group_receipts(updated);
        CREATE TABLE IF NOT EXISTS group_holds (
            chat_id TEXT NOT NULL, message_id TEXT NOT NULL, owner TEXT NOT NULL,
            priority INTEGER NOT NULL, until REAL NOT NULL,
            PRIMARY KEY(chat_id, message_id, owner),
            FOREIGN KEY(chat_id,message_id) REFERENCES group_inbox(chat_id,message_id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_holds_expiry ON group_holds(until);
    """)

    from core.groups.schema import add_columns
    # The job shares its source's retention, deletion and edit lifecycle.
    add_columns(conn, "group_inbox", media_state="TEXT", media_policy="TEXT", media_due="REAL",
                media_attempt="INTEGER NOT NULL DEFAULT 0", media_result="TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_group_media_due ON group_inbox(media_due,seq) "
                 "WHERE media_state IN ('queued','loading')")

    # A notification may be visible only in this short-lived inbox. Never
    # keep its text in an optional debug capture after the original is gone.
    # The in-memory shadow store deliberately has no journal.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='group_turn_details'").fetchone():
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS expire_group_preview AFTER DELETE ON group_inbox
            WHEN NOT EXISTS (SELECT 1 FROM group_message_meta m WHERE m.chat_id=OLD.chat_id
                AND m.topic_id=OLD.topic_id AND m.message_id=OLD.message_id AND m.version=OLD.version)
            BEGIN
                DELETE FROM group_turn_details WHERE chat_id=OLD.chat_id AND topic_id=OLD.topic_id
                    AND EXISTS (SELECT 1 FROM json_each(sources)
                        WHERE json_extract(value,'$[2]')=OLD.seq);
            END
        """)


def _decode(conn, row) -> GroupEvent:
    meta = json.loads(row["payload"])
    for field in ("mentions", "usernames"):
        meta[field] = tuple(meta[field])
    text = row["body"]
    if text is None and row["chunk_id"]:
        archived = conn.execute("SELECT content FROM chunks WHERE chunk_id=? AND chat_id=?",
                                (row["chunk_id"], row["chat_id"])).fetchone()
        text = archived[0] if archived else ""
        if meta["kind"] != "text":
            text = text.removeprefix(f"[{meta['kind']}]").lstrip()
    return GroupEvent(ConversationKey(row["chat_id"], row["topic_id"]), row["message_id"],
                      row["author_id"], row["sent"], text or "", row["version"], row["seq"],
                      row["received"], parent_id=row["parent_id"], **meta)


def message(conn, key: ConversationKey, message_id: str) -> GroupEvent | None:
    """Read only within the given topic, even when the caller supplied a valid ID."""
    row = conn.execute("SELECT * FROM group_inbox WHERE chat_id=? AND topic_id=? AND message_id=?",
                       (*key.ids, message_id)).fetchone()
    return _decode(conn, row) if row else None


def current(conn, event: GroupEvent) -> bool:
    """A re-delivered ID after the dedup interval cannot validate an old decision."""
    return bool(conn.execute("""
        SELECT 1 FROM group_inbox WHERE chat_id=? AND topic_id=? AND message_id=?
        AND version=? AND seq=?
    """, (*event.key.ids, *event.ref, event.seq)).fetchone())


def deleted(conn, key: ConversationKey, message_id: str) -> bool:
    """Check a tombstone before attempting to hydrate a parent or old history."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='group_forgotten_sources'").fetchone():
        from core.groups.forgetting import known
        if known(conn, key.chat_id, message_id):
            return True
    return bool(conn.execute("""
        SELECT 1 FROM group_receipts WHERE chat_id=? AND message_id=? AND deleted=1
    """, (key.chat_id, message_id)).fetchone())


def boundary(conn, key: ConversationKey) -> int:
    """Upper bound for a snapshot of a conversation."""
    return conn.execute("SELECT coalesce(max(seq),0) FROM group_inbox WHERE chat_id=? AND topic_id=?",
                        key.ids).fetchone()[0]


def timeline(conn, key: ConversationKey, *, through: int | None = None, after: int = 0,
             before_id: str | None = None, limit: int = DEFAULTS.topic) -> list[GroupEvent]:
    """Take a bounded tail, ordered by Telegram ID, from an arrival snapshot."""
    sql = "SELECT * FROM group_inbox WHERE chat_id=? AND topic_id=? AND seq>?"
    args = [*key.ids, after]
    if through is not None:
        sql += " AND seq<=?"
        args.append(through)
    if before_id is not None:
        sql += " AND CAST(message_id AS INTEGER)<?"
        args.append(int(before_id))
    sql += " ORDER BY CAST(message_id AS INTEGER) DESC LIMIT ?"
    rows = conn.execute(sql, (*args, limit)).fetchall()
    return [_decode(conn, r) for r in reversed(rows)]


def hold(conn, events: list[GroupEvent], owner: str, until: float, *, priority: int) -> None:
    """Keep sources for bookmarks (1), notices (2) and in-flight turns (3)."""
    conn.executemany("""
        INSERT OR REPLACE INTO group_holds(chat_id,message_id,owner,priority,until)
        SELECT chat_id,message_id,?,?,? FROM group_inbox WHERE seq=? AND version=?
    """, [(owner, priority, until, e.seq, e.version) for e in events])


def release(conn, owner: str) -> None:
    """Release every reference owned by one UUID."""
    conn.execute("DELETE FROM group_holds WHERE owner=?", (owner,))


def _trim(conn, chat_id: str, topic: str | None, limit: int) -> None:
    predicate = "chat_id=?" if topic is None else "chat_id=? AND topic_id=?"
    params = (chat_id,) if topic is None else (chat_id, topic)
    count = conn.execute(f"SELECT count(*) FROM group_inbox WHERE {predicate}", params).fetchone()[0]
    if count <= limit:
        return
    # In-flight turns outrank all other holds. If only protected rows remain,
    # drop the new background item before invalidating an open turn.
    conn.execute(f"""
        DELETE FROM group_inbox WHERE seq IN (
            SELECT seq FROM group_inbox i WHERE {predicate}
            ORDER BY coalesce((SELECT max(priority) FROM group_holds h
                WHERE h.chat_id=i.chat_id AND h.message_id=i.message_id), 0), seq LIMIT ?
        )
    """, (*params, count - limit))


def _trim_receipts(conn, chat_id, limits):
    conn.execute("""
        DELETE FROM group_receipts WHERE rowid IN (
            SELECT rowid FROM group_receipts WHERE chat_id=?
            ORDER BY updated DESC, rowid DESC LIMIT -1 OFFSET ?
        )
    """, (chat_id, limits.receipts))


def prune(conn, *, now: float | None = None, limits: Retention = DEFAULTS, startup: bool = False):
    """Expire bounded data on boot, on arrival and during quiet periods."""
    now = time.time() if now is None else now
    conn.execute("DELETE FROM group_holds WHERE until<=?", (now,))
    conn.execute("""
        DELETE FROM group_inbox AS i WHERE received<=? AND NOT EXISTS (
            SELECT 1 FROM group_holds h WHERE h.chat_id=i.chat_id AND h.message_id=i.message_id
        )
    """, (now - limits.seconds,))
    conn.execute("DELETE FROM group_receipts WHERE updated<=?", (now - limits.receipt_seconds,))
    if startup:
        for chat, topic in conn.execute("SELECT DISTINCT chat_id,topic_id FROM group_inbox").fetchall():
            _trim(conn, chat, topic, limits.topic)
        for (chat,) in conn.execute("SELECT chat_id FROM group_receipts UNION SELECT chat_id FROM group_inbox"):
            _trim(conn, chat, None, limits.group)
            _trim_receipts(conn, chat, limits)


def accept(conn, event: GroupEvent, *, now: float | None = None,
           limits: Retention = DEFAULTS) -> GroupEvent | None:
    """Register one new version before enrichment. Replays and tombstones are inert."""
    now = time.time() if now is None else now
    chat, topic = event.key.ids
    mid = event.message_id
    if (not mid.isascii() or not mid.isdecimal() or len(mid) > 19 or mid.startswith("0")
            or not 0 < int(mid) < 2**63 or event.version < 0):
        raise ValueError("Invalid message identity")
    prune(conn, now=now, limits=limits)
    receipt = conn.execute("SELECT version, deleted FROM group_receipts WHERE chat_id=? AND message_id=?",
                           (chat, mid)).fetchone()
    if receipt and (receipt[1] or receipt[0] >= event.version):
        return None
    old = conn.execute("SELECT * FROM group_inbox WHERE chat_id=? AND message_id=?", (chat, mid)).fetchone()
    if old and (old["topic_id"] != topic or old["version"] >= event.version
                or old["author_id"] != event.author_id):
        return None
    if old:
        # Keep applicable bookmark holds, revoke version-bound grants by changing seq.
        conn.execute("DELETE FROM group_holds WHERE chat_id=? AND message_id=? AND priority>1", (chat, mid))
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='group_profiles'").fetchone():
        from core.groups import forgetting, invalidation
        if not forgetting.permitted(conn, event):
            return None
        previous = conn.execute("SELECT version,audience_version FROM group_message_meta WHERE chat_id=? AND message_id=?",
                                (chat, mid)).fetchone()
        if not previous:
            previous = conn.execute("""
                SELECT source_version,audience_version FROM memory_evidence WHERE chat_id=? AND message_id=?
                AND retained=1 ORDER BY source_version DESC LIMIT 1
            """, (chat, mid)).fetchone()
        if previous and previous[0] >= event.version:
            return None
        if old or previous or (event.version and invalidation.known(conn, chat, mid)):
            invalidation.revoke(conn, chat, mid)
        profile = conn.execute("SELECT audience_version FROM group_profiles WHERE chat_id=?", (chat,)).fetchone()
        if profile:
            version = previous[1] if previous else profile[0]
            if old:
                version = json.loads(old["payload"]).get("audience_version", 0)
            event = replace(event, audience_version=version)
    meta = asdict(event)
    for field in ("key", "message_id", "author_id", "sent", "text", "version", "seq", "received", "parent_id"):
        del meta[field]
    seq = conn.execute("""
        INSERT INTO group_inbox(chat_id, topic_id, message_id, version, received, sent,
                                author_id, parent_id, payload, body)
        VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(chat_id, message_id) DO UPDATE SET
            seq=excluded.seq, version=excluded.version, payload=excluded.payload,
            parent_id=excluded.parent_id, body=excluded.body, chunk_id=NULL,
            media_state=NULL, media_policy=NULL, media_due=NULL, media_attempt=0, media_result=NULL
        RETURNING seq
    """, (chat, topic, mid, event.version, now, event.sent, event.author_id, event.parent_id,
          json.dumps(meta, ensure_ascii=False), event.text)).fetchone()[0]
    conn.execute("INSERT OR REPLACE INTO group_receipts VALUES(?,?,?,0,?)", (chat, mid, event.version, now))
    _trim_receipts(conn, chat, limits)
    _trim(conn, chat, topic, limits.topic)
    _trim(conn, chat, None, limits.group)
    item = replace(event, seq=seq, received=old["received"] if old else now)
    return item if current(conn, item) else None


def remove(conn, chat_id: str, message_id: str, *, now: float | None = None,
           limits: Retention = DEFAULTS) -> None:
    """A Telegram deletion has no topic. Its message ID is unique within the chat."""
    now = time.time() if now is None else now
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='group_message_meta'").fetchone():
        from core.groups import invalidation
        invalidation.revoke(conn, chat_id, message_id)
    from core.action_journal import revoke_group_source
    revoke_group_source(conn,chat_id,message_id)
    conn.execute("DELETE FROM group_inbox WHERE chat_id=? AND message_id=?", (chat_id, message_id))
    conn.execute("INSERT OR REPLACE INTO group_receipts VALUES(?,?,0,1,?)", (chat_id, message_id, now))
    _trim_receipts(conn, chat_id, limits)


def enrich(conn, event: GroupEvent) -> bool:
    """Fill verified identity and parent metadata only for the registered version."""
    return bool(conn.execute("""
        UPDATE group_inbox SET payload=json_set(payload,'$.author_kind',?,'$.author_name',?,
                                               '$.parent_author',?)
        WHERE seq=? AND chat_id=? AND topic_id=? AND message_id=? AND version=?
    """, (event.author_kind, event.author_name, event.parent_author, event.seq,
          *event.key.ids, *event.ref)).rowcount)
