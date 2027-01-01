"""
core/memory/eternal.py — Mila's eternal (autobiographical) memory.
"""

import json
import hashlib
import re
from contextlib import closing
import uuid
from datetime import datetime, timezone
from typing import List, Dict, Optional, Any

from core.db import get_conn
from core.local_time import local_iso


def _ensure_table():
    conn = get_conn()
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS mila_memory_chunks (
                chunk_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                content_md TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now')),
                version INTEGER DEFAULT 1,
                is_active INTEGER DEFAULT 1,
                importance REAL DEFAULT 0.5
            )
        """)
        conn.execute("""CREATE TABLE IF NOT EXISTS eternal_provenance (
            chunk_id TEXT PRIMARY KEY, card_digest TEXT NOT NULL, sources TEXT NOT NULL,
            event_start TEXT, event_end TEXT
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS eternal_reviewed (
            diary_id INTEGER NOT NULL, source_digest TEXT NOT NULL,
            PRIMARY KEY(diary_id, source_digest)
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS eternal_versions (
            chunk_id TEXT NOT NULL, version INTEGER NOT NULL, snapshot TEXT NOT NULL,
            PRIMARY KEY(chunk_id, version)
        )""")
        conn.commit()
    finally:
        conn.close()


def add_chunk(title: str, content_md: str, importance: float = 0.5,
              chunk_id: str | None = None) -> str:
    _ensure_table()
    # Callers that stage the undo record first pass a pre-generated id (S16).
    chunk_id = chunk_id or str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    conn = get_conn()
    try:
        conn.execute(
            """INSERT INTO mila_memory_chunks 
               (chunk_id, title, content_md, created_at, updated_at, version, is_active, importance)
               VALUES (?, ?, ?, ?, ?, 1, 1, ?)""",
            (chunk_id, title, content_md, now, now, importance)
        )
        conn.commit()
        print(f"[MilaMemory] Added chunk '{title}' ({chunk_id[:8]}...)")
        return chunk_id
    finally:
        conn.close()


def update_chunk(chunk_id: str, title: str = None, content_md: str = None, 
                 importance: float = None) -> bool:
    _ensure_table()
    conn = get_conn()
    try:
        cur = conn.execute(
            "SELECT version FROM mila_memory_chunks WHERE chunk_id=? AND is_active=1",
            (chunk_id,)
        )
        row = cur.fetchone()
        if not row:
            print(f"[MilaMemory] Chunk {chunk_id} not found or inactive")
            return False

        current_version = row["version"]
        now = datetime.now(timezone.utc).isoformat()

        updates = ["updated_at=?", "version=?"]
        params = [now, current_version + 1]

        if title is not None:
            updates.append("title=?")
            params.append(title)
        if content_md is not None:
            updates.append("content_md=?")
            params.append(content_md)
        if importance is not None:
            updates.append("importance=?")
            params.append(importance)

        params.append(chunk_id)
        conn.execute(
            f"UPDATE mila_memory_chunks SET {', '.join(updates)} WHERE chunk_id=?",
            params
        )
        conn.commit()
        print(f"[MilaMemory] Updated chunk '{chunk_id[:8]}...' to v{current_version + 1}")
        return True
    finally:
        conn.close()


def deactivate_chunk(chunk_id: str) -> bool:
    _ensure_table()
    conn = get_conn()
    try:
        conn.execute(
            "UPDATE mila_memory_chunks SET is_active=0, updated_at=? WHERE chunk_id=?",
            (datetime.now(timezone.utc).isoformat(), chunk_id)
        )
        conn.commit()
        print(f"[MilaMemory] Deactivated chunk {chunk_id[:8]}...")
        return True
    finally:
        conn.close()


def get_all_active_chunks() -> List[Dict]:
    _ensure_table()
    conn = get_conn()
    try:
        cur = conn.execute(
            """SELECT chunk_id, title, content_md, created_at, updated_at, 
                      version, is_active, importance 
               FROM mila_memory_chunks 
               WHERE is_active=1 
               ORDER BY created_at ASC"""
        )
        return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def get_chunk(chunk_id: str) -> Optional[Dict]:
    _ensure_table()
    conn = get_conn()
    try:
        cur = conn.execute(
            "SELECT * FROM mila_memory_chunks WHERE chunk_id=?",
            (chunk_id,)
        )
        row = cur.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_chunks_metadata() -> List[Dict]:
    """Return chunk metadata with local timestamps for the reflection prompt."""
    _ensure_table()
    conn = get_conn()
    try:
        cur = conn.execute(
            """SELECT chunk_id, title, created_at, updated_at, 
                      version, importance 
               FROM mila_memory_chunks 
               WHERE is_active=1 
               ORDER BY created_at ASC"""
        )
        return [
            {**row, "created_at": local_iso(row["created_at"]), "updated_at": local_iso(row["updated_at"])}
            for row in cur
        ]
    finally:
        conn.close()


def get_all_chunks_markdown() -> str:
    chunks = get_all_active_chunks()
    if not chunks:
        return "[No eternal memory chunks yet]"

    lines = ["# Mila's Eternal Memory", ""]
    for chunk in chunks:
        lines.append(f"## {chunk['title']}")
        created = local_iso(chunk["created_at"])
        updated = local_iso(chunk["updated_at"])
        lines.append(f"*Created: {created} | Updated: {updated} | v{chunk['version']}*")
        lines.append("")
        lines.append(chunk['content_md'])
        lines.append("")
        lines.append("---")
        lines.append("")

    return "\n".join(lines)


def get_chunk_count() -> int:
    _ensure_table()
    conn = get_conn()
    try:
        cur = conn.execute("SELECT COUNT(*) as cnt FROM mila_memory_chunks WHERE is_active=1")
        row = cur.fetchone()
        return row["cnt"] if row else 0
    finally:
        conn.close()


# These are own autobiographical notes, not records of facts about other users.
# The separate metadata tables preserve the pre-existing cards and API unchanged.
def _digest(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def diary_digest(row):
    # Archiving, hourly-review bookkeeping and export do not change evidence.
    return _digest({key: row.get(key) for key in
                    ("id", "content_md", "category", "created_at", "updated_at", "original_sources")})


def card_digest(row):
    return _digest({key: row.get(key) for key in
                    ("chunk_id", "title", "content_md", "importance", "created_at", "updated_at", "version", "is_active")})


def verified_cards(conn, rows):
    """Return only active, still-supported cards. Missing/legacy metadata is not evidence."""
    by_id = {str(row["id"]): diary_digest(row) for row in rows}
    cards = []
    for row in conn.execute("""SELECT c.*, p.card_digest, p.sources, p.event_start,p.event_end
            FROM mila_memory_chunks c JOIN eternal_provenance p USING (chunk_id)
            WHERE c.is_active=1"""):
        row = dict(row)
        try:
            sources = json.loads(row["sources"])
            if (not isinstance(sources, dict) or not sources or
                    any(by_id.get(cid) != rev for cid, rev in sources.items()) or
                    card_digest(row) != row["card_digest"]):
                continue
        except (ValueError, TypeError):
            continue
        cards.append({**row, "sources": sources})
    return cards


_STOP_WORDS = set("я мы ты он она они это там тут было есть про как что для при где когда был было была моя мне меня remember recall memory diary about the and what when".split())


def relevance(query, body):
    """Cheap Unicode lexical recall, including simple Russian word inflections."""
    body = body.casefold().replace("ё", "е")
    query = query.casefold().replace("ё", "е").strip()
    if not query:
        return 0
    words = set(re.findall(r"\w+", body))
    terms = [word for word in dict.fromkeys(re.findall(r"\w+", query))
             if len(word) >= 2 and word not in _STOP_WORDS][:16]
    score = 0
    for term in terms:
        if term in words:
            score += 4
        elif len(term) >= 5 and any(w.startswith(term[:-2]) for w in words):
            score += 1
    return score + (8 if query in body else 0)


def search_autobiography(query, *, seen=None, limit=3):
    """Private caller only. Bounded results; no provider call or third vector index.

    A card must have exact source revisions. Raw diary records (including archived)
    are explicitly marked as notes, not verified claims. Legacy ungrounded
    cards/notes remain stored for owner inspection, not automatically recalled.
    """
    from core.diary.manager import get_memory_diary_sources, valid_original_sources
    seen = seen if seen is not None else set()
    limit = min(3, max(0, limit))
    _ensure_table()
    with closing(get_conn()) as conn:
        rows = get_memory_diary_sources(conn=conn)
        cards = verified_cards(conn, rows)
        by_id = {str(row["id"]): row for row in rows}
        candidates = []
        for card in cards:
            score = relevance(query, card["title"] + " " + card["content_md"] + " " +
                              (card["event_start"] or "") + " " + (card["event_end"] or ""))
            source_ids = list(card["sources"])
            if score:
                candidates.append((score, 1, {
                    "kind": "eternal", "id": card["chunk_id"], "title": card["title"][:160],
                    "content": card["content_md"][:600], "event_start": card["event_start"],
                    "event_end": card["event_end"], "recorded_at": local_iso(card["created_at"]),
                    "updated_at": local_iso(card["updated_at"]), "source_ids": source_ids,
                }))
        for row in rows:
            score = relevance(query, row["content_md"] + " " + local_iso(row["created_at"]))
            if score:
                candidates.append((score, 0, {
                    "kind": "diary", "id": str(row["id"]), "title": "Личная запись",
                    "content": row["content_md"][:600], "event_start": None,
                    "event_end": None, "recorded_at": local_iso(row["created_at"]),
                    "updated_at": local_iso(row["updated_at"]), "source_ids": [str(row["id"])],
                }))
        results = []
        # Prefer verified cards, then relevancy/date; never give both diary and
        # its compressed card in one turn, even on repeated searches.
        candidates.sort(key=lambda c:(c[1], c[0], c[2]["recorded_at"]), reverse=True)
        for _, _, item in candidates:
            if len(results) >= limit:
                break
            keys = {f"eternal:{item['kind']}:{item['id']}", *(
                    f"eternal:diary:{cid}" for cid in item["source_ids"])}
            if keys & seen:
                continue
            if not all(valid_original_sources(by_id[cid],conn,remember=True) for cid in item["source_ids"]):
                continue
            seen.update(keys)
            results.append(item)
        return results
