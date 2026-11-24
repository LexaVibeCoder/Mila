"""
core/memory/eternal.py — Mila's eternal (autobiographical) memory.
"""

import json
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
