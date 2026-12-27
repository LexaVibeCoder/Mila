"""
core/context/buffer.py — Context Buffer for Mila's working memory.
"""

import os
import sqlite3
from datetime import datetime, timezone
from time import sleep
from typing import List, Dict, Tuple

from config import settings
from core.local_time import local_iso, now_local
from core.llm.counter import count_tokens


CONTEXT_DB_PATH = settings.CONTEXT_DB_PATH


def _get_conn():
    db_dir = os.path.dirname(CONTEXT_DB_PATH)
    if db_dir and not os.path.exists(db_dir):
        os.makedirs(db_dir, exist_ok=True)
    # timeout=30 + busy_timeout: bot and Observatory write from two
    # processes — wait instead of failing with "database is locked".
    conn = sqlite3.connect(CONTEXT_DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        # A second process opening a fresh database can contend with the
        # journal-mode switch before SQLite starts honoring its busy timeout.
        for attempt in range(5):
            try:
                conn.execute("PRAGMA journal_mode=WAL").fetchone()
                break
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or attempt == 4:
                    raise
                sleep(0.02 * (attempt + 1))
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def _table_name(chat_id: str) -> str:
    safe = "".join(c if c.isalnum() else "_" for c in chat_id)
    return f"chat_{safe}"


def ensure_chat_table(chat_id: str):
    table = _table_name(chat_id)
    conn = _get_conn()
    try:
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS [{table}] (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                content TEXT NOT NULL,
                type TEXT NOT NULL CHECK(type IN ('message', 'summary')),
                source_chunk_id TEXT,
                token_count INTEGER DEFAULT 0,
                role TEXT NOT NULL DEFAULT '',
                kind TEXT DEFAULT 'text',
                created_at TEXT DEFAULT (datetime('now'))
            )
        """)
        try:
            conn.execute(f"ALTER TABLE [{table}] ADD COLUMN token_count INTEGER DEFAULT 0")
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute(f"ALTER TABLE [{table}] ADD COLUMN role TEXT NOT NULL DEFAULT ''")
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute(f"ALTER TABLE [{table}] ADD COLUMN kind TEXT DEFAULT 'text'")
        except sqlite3.OperationalError:
            pass
        conn.commit()
    finally:
        conn.close()


def format_created_at_local(raw) -> str:
    """Render a stored UTC timestamp in the configured local zone (display only).

    Context rows are stored in UTC (S12); prompts, panel output and anything
    comparing them to "now" must convert at the edge. Rows written before the
    UTC switch were local wall-clock — they age out of the buffer quickly
    (``MAX_STM_MESSAGES`` + summarization), so no per-row marker is kept.
    """
    if not raw:
        return ""
    return local_iso(str(raw), display_format="%Y-%m-%d %H:%M:%S")


def push_message(chat_id: str, content: str, source_chunk_id: str = None, role: str = "user", kind: str = "text"):
    ensure_chat_table(chat_id)
    table = _table_name(chat_id)
    token_count = count_tokens(content)
    # Storage is UTC (S12); local time is produced only at display/prompt edges
    # via ``format_created_at_local``.
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    conn = _get_conn()
    try:
        # A late delivery callback must not reinsert the previous wording.
        from core import db
        if source_chunk_id and os.path.isfile(db.DB_PATH):
            conn.execute("ATTACH DATABASE ? AS canonical", (db.DB_PATH,))
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM canonical.sqlite_master WHERE name='private_original_state'").fetchone():
                changed = conn.execute("""SELECT s.deleted,c.content,c.kind,c.token_count
                    FROM canonical.private_original_state s LEFT JOIN canonical.private_chunks c USING(chunk_id)
                    WHERE s.chat_id=? AND s.chunk_id=?""",(chat_id,source_chunk_id)).fetchone()
                if changed:
                    if changed[0] or changed[1] is None:
                        return
                    content,kind,token_count = changed[1:]
            if conn.execute(f"SELECT 1 FROM [{table}] WHERE type='message' AND source_chunk_id=?",
                            (source_chunk_id,)).fetchone():
                return
        try:
            conn.execute(
                f"INSERT INTO [{table}] (content, type, source_chunk_id, token_count, role, kind, created_at) VALUES (?, 'message', ?, ?, ?, ?, ?)",
                (content, source_chunk_id, token_count, role, kind, ts)
            )
        except sqlite3.OperationalError:
            # Old table without kind column
            conn.execute(
                f"INSERT INTO [{table}] (content, type, source_chunk_id, token_count, role, created_at) VALUES (?, 'message', ?, ?, ?, ?)",
                (content, source_chunk_id, token_count, role, ts)
            )
        conn.commit()
    finally:
        conn.close()


def push_summary(chat_id: str, summary_text: str):
    ensure_chat_table(chat_id)
    table = _table_name(chat_id)
    token_count = count_tokens(summary_text)
    # Storage is UTC (S12): every other subsystem (sleep_state, memories)
    # stores UTC, so summaries must not drift by the local offset.
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    conn = _get_conn()
    try:
        conn.execute(
            f"INSERT INTO [{table}] (content, type, token_count, created_at) VALUES (?, 'summary', ?, ?)",
            (summary_text, token_count, ts)
        )
        conn.commit()
    finally:
        conn.close()


def summary_sources_restorable(chat_id, rows, *, conn=None, schema="main") -> bool:
    """A partly linked summary must be reversible without guessing provenance.

    Entirely old, unlinked batches retain the legacy behavior. Once at least
    one original can be corrected via Telegram, every message in that batch
    must have its authoritative content recoverable when the summary is
    invalidated. No archive IDs are manufactured for a legacy buffer row.
    Called as a preflight for sleep, and again under the actual write lock.
    """
    ids = {row["source_chunk_id"] for row in rows}
    linked = {cid for cid in ids if cid}
    if not linked:
        return True
    if linked != ids:
        return False
    if schema not in ("main", "canonical"):
        raise ValueError("Invalid canonical source schema")
    if conn is None:
        from core import db
        from contextlib import closing
        if not os.path.isfile(db.DB_PATH):
            return False
        with closing(db.get_conn()) as original_db:
            return summary_sources_restorable(chat_id, rows, conn=original_db)
    import json
    recoverable = {r[0] for r in conn.execute(
        f"SELECT chunk_id FROM {schema}.private_chunks WHERE chat_id=? AND "
        "content IS NOT NULL AND chunk_id IN (SELECT value FROM json_each(?))",
        (str(chat_id), json.dumps(list(linked))))}
    return recoverable == linked


def compress_messages_into_summary(
    chat_id: str, summary_text: str, message_ids: List[int], *, expected_rows=None, marker=None
) -> Tuple[int | None, int]:
    """Insert the summary and delete the summarized messages in one transaction.

    Returns ``(summary_entry_id, deleted_rowcount)``. Removing the messages and
    adding the summary must never be split (S8): a crash in between would leave
    both the summary and the messages (duplicate on retry) or only the summary.
    The rowcount is the real number of deleted rows (S9), never a model claim.
    """
    ensure_chat_table(chat_id)
    table = _table_name(chat_id)
    token_count = count_tokens(summary_text)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    conn = _get_conn()
    try:
        try:
            from core import db
            canonical = os.path.isfile(db.DB_PATH)
            if canonical:
                conn.execute("ATTACH DATABASE ? AS canonical", (db.DB_PATH,))
            conn.execute("BEGIN IMMEDIATE")
            ids = [int(i) for i in (message_ids or [])]
            if expected_rows is not None:
                if not ids or len(ids) != len(set(ids)) or ids != [r["id"] for r in expected_rows]:
                    raise ValueError("Invalid summary snapshot")
                ph = ",".join("?" for _ in ids)
                rows = conn.execute(
                    f"SELECT * FROM [{table}] WHERE type='message' AND id IN ({ph})",ids).fetchall()
                actual = {r["id"]:dict(r) for r in rows}
                if len(actual)!=len(ids) or any(
                    any(actual[r["id"]].get(k)!=v for k,v in r.items()) for r in expected_rows):
                    raise ValueError("Context changed after the summary snapshot")
            if ids:
                marks = ",".join("?" for _ in ids)
                rows = conn.execute(f"SELECT source_chunk_id FROM [{table}] "
                                    f"WHERE type='message' AND id IN ({marks})", ids).fetchall()
                if any(row["source_chunk_id"] for row in rows) and (
                    not canonical or not summary_sources_restorable(chat_id, rows, conn=conn, schema="canonical")
                ):
                    raise ValueError("Summary contains originals that cannot be restored")
            cur = conn.execute(
                f"INSERT INTO [{table}] (content, type, token_count, created_at, source_chunk_id) VALUES (?, 'summary', ?, ?, ?)",
                (summary_text, token_count, ts, marker)
            )
            summary_id = cur.lastrowid
            removed = 0
            if ids:
                conn.execute("""CREATE TABLE IF NOT EXISTS private_summary_sources(
                    chat_id TEXT NOT NULL, summary_id INTEGER NOT NULL,chunk_id TEXT NOT NULL,
                    row_id INTEGER NOT NULL, role TEXT, created_at TEXT,
                    PRIMARY KEY(chat_id,summary_id,chunk_id))""")
                marks = ",".join("?" for _ in ids)
                conn.execute(f"INSERT OR IGNORE INTO private_summary_sources SELECT ?,?,source_chunk_id,id,role,created_at "
                             f"FROM [{table}] WHERE id IN ({marks}) AND type='message' AND source_chunk_id IS NOT NULL",
                             (chat_id,summary_id,*ids))
                placeholders = ",".join("?" for _ in ids)
                del_cur = conn.execute(
                    f"DELETE FROM [{table}] WHERE id IN ({placeholders}) AND type='message'",
                    ids
                )
                removed = del_cur.rowcount or 0
            conn.commit()
            return summary_id, removed
        except Exception:
            conn.rollback()
            raise
    finally:
        # Callers rely on "exception ⇒ nothing was written". A close error after
        # commit would break that invariant, so it must never propagate.
        try:
            conn.close()
        except Exception:
            pass


def _forget_summary_sources(conn, chat_id: str, summary_id: int):
    # Undoing a summary must also undo its source membership. Otherwise a
    # later original edit can resurrect rows unrelated to the current summary.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='private_summary_sources'").fetchone():
        conn.execute("DELETE FROM private_summary_sources WHERE chat_id=? AND summary_id=?",
                     (chat_id, summary_id))


def delete_entry(chat_id: str, entry_id: int) -> int:
    """Delete one context row by id. Used by rollback to drop a staged summary."""
    ensure_chat_table(chat_id)
    table = _table_name(chat_id)
    conn = _get_conn()
    try:
        cur = conn.execute(f"DELETE FROM [{table}] WHERE id=?", (int(entry_id),))
        if cur.rowcount:
            _forget_summary_sources(conn, chat_id, int(entry_id))
        conn.commit()
        return cur.rowcount or 0
    finally:
        conn.close()


def delete_summary_matching(chat_id: str, summary_text: str) -> int:
    """Delete the newest summary row with exactly this text (rollback fallback).

    Only needed when the staged payload has no summary row id — a crash between
    the insert and the payload update. Exact text match keeps the blast radius
    to the summary this session produced.
    """
    ensure_chat_table(chat_id)
    table = _table_name(chat_id)
    conn = _get_conn()
    try:
        row = conn.execute(
            f"SELECT id FROM [{table}] WHERE type='summary' AND content=? "
            f"ORDER BY id DESC LIMIT 1",
            (summary_text,)
        ).fetchone()
        if not row:
            return 0
        cur = conn.execute(f"DELETE FROM [{table}] WHERE id=?", (row["id"],))
        if cur.rowcount:
            _forget_summary_sources(conn, chat_id, row["id"])
        conn.commit()
        return cur.rowcount or 0
    finally:
        conn.close()


def restore_messages(chat_id: str, rows: List[Dict], *, marker=None) -> int:
    """Re-insert context rows deleted by a summary, keeping their original ids.

    Undo path for ``compress_messages_into_summary`` (S2). ``INSERT OR IGNORE``
    makes a repeated rollback harmless.
    """
    if not rows:
        return 0
    ensure_chat_table(chat_id)
    table = _table_name(chat_id)
    conn = _get_conn()
    try:
        from core import db
        canonical = False
        if any(r.get("source_chunk_id") for r in rows) and os.path.isfile(db.DB_PATH):
            conn.execute("ATTACH DATABASE ? AS canonical", (db.DB_PATH,))
            canonical = bool(conn.execute("SELECT 1 FROM canonical.sqlite_master "
                                          "WHERE name='private_original_state'").fetchone())
        conn.execute("BEGIN IMMEDIATE")
        if marker is not None:
            owned = conn.execute(f"DELETE FROM [{table}] WHERE type='summary' AND source_chunk_id=? RETURNING id", (marker,)).fetchall()
            if len(owned) != 1:
                return 0  # CAS never applied, already undone, or since revoked
            _forget_summary_sources(conn, chat_id, owned[0]["id"])
        restored = 0
        for r in rows:
            if canonical and r.get("source_chunk_id"):
                revision = conn.execute("""SELECT s.deleted,c.content,c.kind,c.token_count
                    FROM canonical.private_original_state s LEFT JOIN canonical.private_chunks c USING(chunk_id)
                    WHERE s.chat_id=? AND s.chunk_id=?""", (chat_id,r["source_chunk_id"])).fetchone()
                if revision:
                    if revision[0] or revision[1] is None:
                        continue
                    r = {**r,"content":revision[1],"kind":revision[2],"token_count":revision[3]}
            cur = conn.execute(
                f"INSERT OR IGNORE INTO [{table}] "
                f"(id, content, type, source_chunk_id, token_count, role, kind, created_at) "
                f"VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    r.get("id"), r.get("content") or "", r.get("type") or "message",
                    r.get("source_chunk_id"), r.get("token_count") or 0,
                    r.get("role") or "", r.get("kind") or "text", r.get("created_at"),
                )
            )
            restored += cur.rowcount or 0
        conn.commit()
        return restored
    finally:
        conn.close()


def get_context(chat_id: str, limit: int = None) -> List[Dict]:
    if limit is None:
        limit = settings.MAX_STM_MESSAGES
    ensure_chat_table(chat_id)
    table = _table_name(chat_id)
    conn = _get_conn()
    try:
        try:
            cur = conn.execute(
                f"SELECT id, content, type, source_chunk_id, token_count, role, kind, created_at FROM [{table}] ORDER BY id DESC LIMIT ?",
                (limit,)
            )
        except Exception:
            cur = conn.execute(
                f"SELECT id, content, type, source_chunk_id, token_count, role, created_at FROM [{table}] ORDER BY id DESC LIMIT ?",
                (limit,)
            )
        rows = [dict(r) for r in cur.fetchall()]
        rows.reverse()
        return rows
    finally:
        conn.close()


def get_total_entries(chat_id: str) -> int:
    ensure_chat_table(chat_id)
    table = _table_name(chat_id)
    conn = _get_conn()
    try:
        cur = conn.execute(f"SELECT COUNT(*) as cnt FROM [{table}]")
        row = cur.fetchone()
        return row["cnt"] if row else 0
    finally:
        conn.close()


def get_total_message_tokens(chat_id: str) -> int:
    ensure_chat_table(chat_id)
    table = _table_name(chat_id)
    conn = _get_conn()
    try:
        cur = conn.execute(
            f"SELECT COALESCE(SUM(token_count), 0) as total_tokens FROM [{table}] WHERE type='message'"
        )
        row = cur.fetchone()
        return row["total_tokens"] if row else 0
    finally:
        conn.close()


def get_context_within_token_limit(chat_id: str, max_tokens: int, with_sources=False) -> List[Dict]:
    """Select whole summaries and a contiguous suffix of messages within the shared budget."""
    if max_tokens <= 0:
        return []
    ensure_chat_table(chat_id)
    table = _table_name(chat_id)
    conn = _get_conn()
    try:
        from core import db
        canonical = with_sources and os.path.isfile(db.DB_PATH)
        if canonical:
            conn.execute("ATTACH DATABASE ? AS canonical", (db.DB_PATH,))
        conn.execute("BEGIN")
        query = f"SELECT * FROM [{table}] WHERE type=? ORDER BY id DESC"
        remaining = max_tokens

        def take_messages():
            nonlocal remaining
            for row in conn.execute(query, ("message",)):
                tokens = row["token_count"] or count_tokens(row["content"])
                if tokens > remaining:
                    break
                remaining -= tokens
                yield dict(row)

        # Pause after reserving at least half the budget in whole recent messages.
        newest_first = take_messages()
        messages = []
        for message in newest_first:
            messages.append(message)
            if remaining <= max_tokens // 2:
                break

        summaries = []
        summary_budget = min(remaining, max_tokens // 2)
        for row in conn.execute(query, ("summary",)):
            if not summary_budget:
                break
            tokens = row["token_count"] or count_tokens(row["content"])
            if tokens <= summary_budget:
                summaries.append(dict(row))
                summary_budget -= tokens
                remaining -= tokens

        messages.extend(newest_first)
        rows = summaries[::-1] + messages[::-1]
        if not canonical:
            return rows
        import json
        from core.memory.source_trace import SourceList
        source_ids = {row["source_chunk_id"] for row in messages if row["source_chunk_id"]}
        if summaries and conn.execute("SELECT 1 FROM sqlite_master WHERE name='private_summary_sources'").fetchone():
            source_ids.update(r[0] for r in conn.execute(
                "SELECT chunk_id FROM private_summary_sources WHERE chat_id=? AND "
                "summary_id IN (SELECT value FROM json_each(?))",(chat_id,json.dumps([s["id"] for s in summaries]))))
        if not source_ids:
            return SourceList(rows,{})
        sources = {c:[chat_id,r] for c,r in conn.execute(
            "SELECT c.chunk_id,coalesce(s.revision,0) FROM canonical.private_chunks c LEFT JOIN "
            "canonical.private_original_state s USING(chunk_id) WHERE c.chat_id=? AND "
            "c.chunk_id IN (SELECT value FROM json_each(?))", (chat_id,json.dumps(list(source_ids))))}
        return SourceList(rows,sources)
    finally:
        conn.close()


def peek_oldest_messages_by_tokens(chat_id: str, target_tokens: int) -> List[Dict]:
    """Read-only preview of the oldest messages (~target_tokens). No deletion."""
    ensure_chat_table(chat_id)
    table = _table_name(chat_id)
    conn = _get_conn()
    try:
        cur = conn.execute(
            f"SELECT id, content, type, source_chunk_id, token_count, role, kind, created_at FROM [{table}] WHERE type='message' ORDER BY id ASC"
        )
        all_messages = [dict(r) for r in cur.fetchall()]

        if not all_messages:
            return []

        selected = []
        accumulated_tokens = 0
        for msg in all_messages:
            msg_tokens = msg.get("token_count", 0) or count_tokens(msg.get("content", ""))
            selected.append(msg)
            accumulated_tokens += msg_tokens
            if accumulated_tokens >= target_tokens:
                break

        return selected
    finally:
        conn.close()


def delete_messages_by_ids(chat_id: str, ids: List[int]) -> int:
    """Delete messages by row ids. Returns the number of rows removed."""
    if not ids:
        return 0
    ensure_chat_table(chat_id)
    table = _table_name(chat_id)
    conn = _get_conn()
    try:
        placeholders = ",".join("?" for _ in ids)
        cur = conn.execute(
            f"DELETE FROM [{table}] WHERE id IN ({placeholders})",
            ids,
        )
        conn.commit()
        return cur.rowcount if cur.rowcount is not None else 0
    finally:
        conn.close()


def pop_oldest_messages_by_tokens(chat_id: str, target_tokens: int) -> List[Dict]:
    """Legacy atomic pop (peek + delete). Prefer peek → summarize → delete."""
    selected = peek_oldest_messages_by_tokens(chat_id, target_tokens)
    if not selected:
        return []
    delete_messages_by_ids(chat_id, [r["id"] for r in selected])
    return selected


def pop_oldest_messages(chat_id: str, count: int) -> List[Dict]:
    ensure_chat_table(chat_id)
    table = _table_name(chat_id)
    conn = _get_conn()
    try:
        cur = conn.execute(
            f"SELECT id, content, type, source_chunk_id, token_count, role, created_at FROM [{table}] WHERE type='message' ORDER BY id ASC LIMIT ?",
            (count,)
        )
        to_remove = [dict(r) for r in cur.fetchall()]

        if not to_remove:
            return []

        ids_to_remove = [r["id"] for r in to_remove]

        placeholders = ",".join("?" for _ in ids_to_remove)
        conn.execute(
            f"DELETE FROM [{table}] WHERE id IN ({placeholders})",
            ids_to_remove
        )
        conn.commit()

        return to_remove
    finally:
        conn.close()


def get_all_chat_ids() -> List[str]:
    conn = _get_conn()
    try:
        cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'chat_%'")
        tables = [r["name"] for r in cur.fetchall()]
        return tables
    finally:
        conn.close()


def get_raw_content_for_llm(chat_id: str, limit: int = None) -> str:
    context = get_context(chat_id, limit=limit)
    if not context:
        return ""

    summaries = [e for e in context if e["type"] == "summary"]
    messages = [e for e in context if e["type"] == "message"]

    parts = []

    if summaries:
        summary_texts = "\n\n".join(s["content"] for s in summaries)
        parts.append(f"[summary of previous conversation:]\n{summary_texts}")

    if messages:
        msg_texts = []
        for m in messages:
            msg_texts.append(m["content"])
        parts.append(f"[latest messages:]\n" + "\n".join(msg_texts))

    return "\n\n".join(parts)
