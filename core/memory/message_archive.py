"""Persist Telegram messages and retrieve them through the existing chunk index."""

import asyncio
import re
import sqlite3
import uuid
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from pathlib import Path

from core import db
from core.context import buffer


def init_archive() -> None:
    """Install message identity and provenance alongside canonical chunks."""
    with closing(db.get_conn()) as conn, conn:
        from core.memory.originals import init_schema
        init_schema(conn)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS message_archive (
                chunk_id TEXT PRIMARY KEY REFERENCES chunks(chunk_id) ON DELETE CASCADE,
                chat_id TEXT NOT NULL,
                telegram_message_id TEXT,
                context_entry_id INTEGER,
                role TEXT,
                UNIQUE(chat_id, telegram_message_id),
                UNIQUE(chat_id, context_entry_id)
            )
        """)
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_archive_telegram_order
                        ON message_archive(chat_id, CAST(telegram_message_id AS INTEGER))
                        WHERE telegram_message_id IS NOT NULL""")


def order_context_messages(chat_id: str, entries: list[dict]) -> list[dict]:
    """Restore Telegram order for originals linked to the conversation buffer."""
    ids = [entry["source_chunk_id"] for entry in entries if entry.get("source_chunk_id")]
    if len(ids) < 2:
        return entries
    identities = {}
    with closing(db.get_conn()) as conn:
        for start in range(0, len(ids), 400):
            batch = ids[start:start + 400]
            identities.update(conn.execute(
                f"""SELECT chunk_id, CAST(telegram_message_id AS INTEGER) FROM message_archive
                     WHERE chat_id=? AND telegram_message_id IS NOT NULL
                     AND chunk_id IN ({','.join('?' for _ in batch)})""", (chat_id, *batch)))
    slots = [index for index, entry in enumerate(entries) if entry.get("source_chunk_id") in identities]
    ordered = sorted((entries[index] for index in slots), key=lambda row: identities[row["source_chunk_id"]])
    result = list(entries)
    for index, entry in zip(slots, ordered):
        result[index] = entry
    return result


def record_message(
    chat_id: str,
    content: str,
    *,
    role: str | None,
    kind: str = "text",
    user_id: str | None = None,
    created_at: str | int | float | datetime | None = None,
    telegram_message_id: str | int | None = None,
    llm_full_response: str | None = None,
    media_path: str | None = None,
    token_count: int = 0,
    transaction: sqlite3.Connection | None = None,
    new_only: bool = False,
) -> str | None:
    """Persist a Telegram message once and retain any later delivery metadata."""
    chat_id = str(chat_id)
    telegram_id = str(telegram_message_id) if telegram_message_id else None
    kind = (kind or "text").strip().lower() or "text"
    content = content or ""
    if kind == "silence" or (kind == "text" and not content.strip()):
        return None
    if not content.strip():
        content = f"[{kind}]"
    if isinstance(created_at, (int, float)):
        created_at = datetime.fromtimestamp(created_at, tz=timezone.utc)
    if isinstance(created_at, datetime):
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        created_at = created_at.astimezone(timezone.utc).isoformat()
    created_at = created_at or datetime.now(timezone.utc).isoformat()

    with closing(db.get_conn()) if transaction is None else nullcontext(transaction) as conn, (
            conn if transaction is None else nullcontext()):
        # A Telegram update and the sending path can both observe the same id.
        if transaction is None:
            conn.execute("BEGIN IMMEDIATE")
        elif not conn.in_transaction:
            raise ValueError("An active write transaction is required")
        state = conn.execute("SELECT revision,deleted FROM private_original_state "
                             "WHERE chat_id=? AND telegram_message_id=?", (chat_id,telegram_id)).fetchone()
        if state and state["deleted"]:
            return None
        existing = conn.execute(
            "SELECT chunk_id FROM message_archive WHERE chat_id=? AND telegram_message_id=?",
            (chat_id, telegram_id),
        ).fetchone()
        if existing:
            if new_only:
                return None  # duplicate: no indexing, buffer, wake-up or sleep queue entry
            if state:  # an old delivery callback must not restore withdrawn metadata
                return existing["chunk_id"]
            chunk_id = existing["chunk_id"]
            if llm_full_response is not None or media_path is not None:
                conn.execute(
                    "UPDATE chunks SET llm_full_response=COALESCE(?, llm_full_response), "
                    "media_path=COALESCE(?, media_path) WHERE chunk_id=?",
                    (llm_full_response, media_path, chunk_id),
                )
            return chunk_id

        chunk_id = str(uuid.uuid4())
        conn.execute("INSERT OR IGNORE INTO chats (chat_id) VALUES (?)", (chat_id,))
        conn.execute(
            """INSERT INTO chunks
               (chunk_id, chat_id, user_id, content, llm_full_response, type,
                token_count, time_start, kind, media_path)
               VALUES (?, ?, ?, ?, ?, 'raw', ?, ?, ?, ?)""",
            (chunk_id, chat_id, user_id, content, llm_full_response,
             token_count, created_at, kind, media_path),
        )
        conn.execute(
            "INSERT INTO message_archive (chunk_id, chat_id, telegram_message_id, role) "
            "VALUES (?, ?, ?, ?)",
            (chunk_id, chat_id, telegram_id, role),
        )
        return chunk_id


def backfill_archive() -> int:
    """Recover originals still in the working buffer without copying known chunks."""
    if not Path(buffer.CONTEXT_DB_PATH).is_file():
        return 0

    with closing(db.get_conn()) as conn:
        chats = {}
        for row in conn.execute("SELECT chat_id FROM chats WHERE chat_kind='private'"):
            chats.setdefault(buffer._table_name(row["chat_id"]), []).append(row["chat_id"])
    count = 0
    with closing(buffer._get_conn()) as source:
        tables = {
            row["name"] for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'chat_*'")
        }
        # A legacy buffer-only private chat may never have reached the main DB.
        for table in tables - chats.keys():
            chat_id = table.removeprefix("chat_")
            if chat_id.isascii() and chat_id.isdecimal():
                chats[table] = [chat_id]
        for table, chat_ids in chats.items():
            if table not in tables or len(chat_ids) != 1:
                continue
            # _table_name normalizes every character to alphanumeric or underscore.
            chat_id = chat_ids[0]
            columns = {r["name"] for r in source.execute(f"PRAGMA table_info([{table}])")}
            role = "role" if "role" in columns else "NULL AS role"
            kind = "kind" if "kind" in columns else "'text' AS kind"
            rows = source.execute(
                f"SELECT id, content, source_chunk_id, created_at, {role}, {kind} "
                f"FROM [{table}] WHERE type='message' AND TRIM(content) != '' ORDER BY id"
            )
            while batch := rows.fetchmany(200):
                count += _backfill_batch(chat_id, batch)
    return count


def _backfill_batch(chat_id: str, rows: list[sqlite3.Row]) -> int:
    count = 0
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM chats WHERE chat_id=? AND chat_kind!='private'",
                        (chat_id,)).fetchone():
            return 0
        for row in rows:
            if row["kind"] == "silence":
                continue
            if row["source_chunk_id"] and conn.execute(
                    "SELECT 1 FROM private_original_state WHERE chunk_id=? AND chat_id=? AND deleted",
                    (row["source_chunk_id"],chat_id)).fetchone():
                continue
            if row["source_chunk_id"] and conn.execute(
                "SELECT 1 FROM private_chunks WHERE chunk_id=? AND chat_id=? "
                "AND TRIM(content) != ''",
                (row["source_chunk_id"], chat_id),
            ).fetchone():
                continue
            if conn.execute(
                "SELECT 1 FROM message_archive WHERE chat_id=? AND context_entry_id=?",
                (chat_id, row["id"]),
            ).fetchone():
                continue
            chunk_id = str(uuid.uuid4())
            conn.execute("INSERT OR IGNORE INTO chats (chat_id) VALUES (?)", (chat_id,))
            conn.execute(
                """INSERT INTO chunks
                   (chunk_id, chat_id, content, type, time_start, kind)
                   VALUES (?, ?, ?, 'archive_context', ?, ?)""",
                (chunk_id, chat_id, row["content"], row["created_at"], row["kind"] or "text"),
            )
            conn.execute(
                "INSERT INTO message_archive (chunk_id, chat_id, context_entry_id, role) "
                "VALUES (?, ?, ?, ?)",
                (chunk_id, chat_id, row["id"], row["role"]),
            )
            count += 1
    return count


_SELECT = """
    SELECT c.faiss_id, c.chunk_id AS message_id, c.chat_id, c.user_id, c.content,
           c.time_start AS created_at, COALESCE(c.kind, 'text') AS kind,
           a.role, a.telegram_message_id, a.context_entry_id, ca.alias AS chat_alias,
           ch.chat_name, COALESCE(NULLIF(u.preferred_name, ''), u.user_name) AS user_name,
           m.media_key AS media_id, m.description AS media_description,coalesce(state.revision,0) AS source_revision
    FROM private_chunks AS c
    LEFT JOIN private_original_state AS state ON state.chunk_id=c.chunk_id
    LEFT JOIN message_archive AS a ON a.chunk_id = c.chunk_id
    LEFT JOIN media_assets AS m ON m.chunk_id = c.chunk_id
    LEFT JOIN chats AS ch ON ch.chat_id = c.chat_id
    LEFT JOIN chat_aliases AS ca ON ca.chat_id = c.chat_id
    LEFT JOIN users AS u ON u.user_id = c.user_id
    WHERE COALESCE(c.type, 'raw') IN ('raw', 'archive_context') AND TRIM(c.content) != ''
      AND COALESCE(c.kind, 'text') != 'silence'
      AND (c.user_id IS NULL OR (c.user_id != 'test-user' AND c.user_id NOT GLOB 'test-user:*'))
"""


def _read_hits(chat_id, *, ids=None, query=None, limit=None, pending_only=False):
    sql = _SELECT + (' AND c.faiss_id IS NULL' if pending_only else '')
    params = []
    if chat_id is not None:
        sql += " AND c.chat_id = ?"
        params.append(chat_id)
    with closing(db.get_conn()) as conn:
        if ids is not None:
            sql += " AND c.faiss_id IN (" + ",".join("?" for _ in ids) + ")"
            params.extend(ids)
        else:
            words = list(dict.fromkeys(re.findall(r"\w+", query.casefold())))[:12]
            if not words:
                return []
            conn.create_function("casefold", 1, str.casefold, deterministic=True)
            terms = " + ".join("(instr(casefold(c.content || ' ' || coalesce(m.description,'')), ?) > 0)"
                               for _ in words)
            sql += f" AND ({terms}) > 0 ORDER BY ({terms}) DESC, julianday(c.time_start) DESC LIMIT ?"
            params.extend([*words, *words, limit])
        return [dict(row) for row in conn.execute(sql, params)]


def _semantic_hits(vector, embedding, chat_id, limit):
    vector.refresh_if_changed()
    total = vector.index.ntotal
    size = min(total, max(32, limit * 2))
    hits = []
    while size:
        distances, labels = vector.search(embedding, k=size)
        # Query only bounded batches of ids to stay below SQLite's parameter cap.
        hits.clear()
        for start in range(0, len(labels), 400):
            candidates = [
                (int(label), float(distance))
                for distance, label in zip(distances[start:start + 400], labels[start:start + 400])
                if label >= 0
            ]
            if not candidates:
                continue
            matched = {
                row.pop("faiss_id"): row
                for row in _read_hits(chat_id, ids=[item[0] for item in candidates])
            }
            for label, distance in candidates:
                if label in matched:
                    hits.append(dict(matched[label], score=1 / (1 + distance)))
                    if len(hits) == limit:
                        return hits
        if size >= total:
            break
        size = min(total, size * 2)
    return hits


def _search_hits(indexer, embedding, chat_id, query, limit):
    hits = []
    if embedding is not None:
        try:
            hits = _semantic_hits(indexer.chunk_vector, embedding, chat_id, limit)
        except Exception as exc:
            print(f"[Archive] chunk index unavailable: {type(exc).__name__}")

    if len(hits) == limit:
        # Exact superseding text must be discoverable before its new embedding is ready.
        exact = [dict(row,score=None) for row in _read_hits(chat_id,query=query,limit=limit,pending_only=True)
                 if query.casefold() in row["content"].casefold()]
        hits = exact + hits
    if len(hits) < limit:
        existing = {row["message_id"] for row in hits}
        rows = _read_hits(chat_id, query=query, limit=limit)
        hits.extend(dict(row, score=None) for row in rows if row["message_id"] not in existing)

    hits = hits[:limit]
    from core.memory import source_trace
    source_trace.remember((r['message_id'],r['chat_id'],r['source_revision']) for r in hits)
    bot_user_id = db.get_bot_user_id() if any(not row["role"] for row in hits) else None
    for row in hits:
        row.pop("faiss_id", None)
        context_entry_id = row.pop("context_entry_id")
        if context_entry_id is not None:
            row["source"] = "legacy_context"
        elif row["telegram_message_id"] is not None:
            row["source"] = "telegram"
        else:
            row["source"] = "legacy_chunk"
        if not row["role"]:
            if bot_user_id and row["user_id"]:
                row["role"] = "assistant" if row["user_id"] == bot_user_id else "user"
            else:
                row["role"] = "unknown"
    return hits


async def search_messages(indexer, chat_id: str | None, query: str, *, limit: int = 10) -> list[dict]:
    """Rank messages by L2 distance and fall back to words for pending vectors."""
    query = query.strip()
    if not query or limit <= 0:
        return []
    try:
        embedding = await asyncio.wait_for(indexer._embed_one(query), timeout=8)
    except Exception as exc:
        print(f"[Archive] semantic search unavailable: {type(exc).__name__}")
        embedding = None
    return await asyncio.to_thread(_search_hits, indexer, embedding, chat_id, query, limit)
