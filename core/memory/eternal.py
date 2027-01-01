"""
core/memory/eternal.py — Mila's eternal (autobiographical) memory.
"""

import json
import hashlib
import re
from contextlib import closing
import uuid
from datetime import date, datetime, timedelta, timezone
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
        ensure_provenance_schema(conn)
        conn.commit()
    finally:
        conn.close()


def ensure_provenance_schema(conn):
    """Idempotent local migration, also safe in the existing publish transaction."""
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
                    ("id", "content_md", "category", "created_at", "updated_at", "original_sources", "recorded_local_at")})


def card_digest(row):
    return _digest({key: row.get(key) for key in
                    ("chunk_id", "title", "content_md", "importance", "created_at", "updated_at", "version", "is_active")})


_MAX_CARD_SOURCES = 32


def _card_query():
    return """SELECT c.*, p.card_digest, p.sources, p.event_start,p.event_end
            FROM mila_memory_chunks c JOIN eternal_provenance p USING (chunk_id)
            WHERE c.is_active=1"""


def _validate_card(conn, row, by_id=None):
    from core.diary.manager import get_memory_diary_sources
    try:
        card = dict(row)
        sources = json.loads(card["sources"])
        if (not isinstance(sources, dict) or not 1<=len(sources)<=_MAX_CARD_SOURCES or
                card_digest(card) != card["card_digest"]):
            return None
        if by_id is None:
            by_id = {str(r["id"]): diary_digest(r)
                     for r in get_memory_diary_sources(conn=conn, ids=sources)}
        if any(by_id.get(cid) != rev for cid, rev in sources.items()):
            return None
        return {**card, "sources": sources}
    except (ValueError,TypeError):
        return None


def iter_verified_cards(conn, *, scorer=None, rows=None):
    """Source-check only candidate rows. SQLite ranks the local archive."""
    by_id = None if rows is None else {str(row["id"]):diary_digest(row) for row in rows}
    query = _card_query()
    if scorer is not None:
        conn.create_function("card_score", 3, scorer, deterministic=True)
        expr = "card_score(c.title,c.content_md,coalesce(p.event_start,'')||' '||coalesce(p.event_end,''))"
        query += " AND "+expr+">0 ORDER BY "+expr+" DESC,c.updated_at DESC,c.chunk_id"
    for row in conn.execute(query):
        card = _validate_card(conn,row,by_id)
        if card is not None:
            yield card


def verified_cards(conn, rows=None):
    return list(iter_verified_cards(conn, rows=rows))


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


def possible_dates(row):
    """Offer only code-resolved dates supported by a diary's literal wording.

    Deliberately conservative; do not make the date of diary entry the date
    of the event. The model still decides which explicit date relates to the
    event, and its reviewer checks that choice against the text.
    """
    day = date.fromisoformat((row.get("recorded_local_at") or local_iso(row["created_at"]))[:10])
    body = row["content_md"].casefold()
    dates = set()
    for word, offset in (("сегодня",0), ("вчера",-1), ("позавчера",-2),
                         ("today",0),("yesterday",-1)):
        if re.search(r"\b" + word + r"\b", body):
            dates.add((day + timedelta(days=offset)).isoformat())
    for candidate in re.findall(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", body):
        try:
            explicit = date.fromisoformat(candidate)
            if explicit <= day:
                dates.add(explicit.isoformat())
        except ValueError:
            pass
    for d, m, y in re.findall(r"(?<!\d)(\d{1,2})\.(\d{1,2})\.(\d{4})(?!\d)", body):
        try:
            explicit = date(int(y), int(m), int(d))
            if explicit <= day:
                dates.add(explicit.isoformat())
        except ValueError:
            pass
    months = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
    for d,m,y in re.findall(r"(?<!\d)(\d{1,2})\s+("+"|".join(months)+r")\s+(\d{4})(?!\d)",body):
        try:
            explicit = date(int(y), months.index(m)+1, int(d))
            if explicit <= day:
                dates.add(explicit.isoformat())
        except ValueError:
            pass
    return sorted(dates)


def night_inputs():
    """Choose one bounded batch of unseen diary revisions, including archived ones."""
    from core.diary.manager import iter_memory_diary_sources
    _ensure_table()
    with closing(get_conn()) as conn:
        reviewed = {(row[0], row[1]) for row in conn.execute(
            "SELECT diary_id,source_digest FROM eternal_reviewed")}
        selected = []
        budget = 8000
        pending = lambda row: (row["id"],diary_digest(row)) not in reviewed
        for row in iter_memory_diary_sources(conn=conn,accept=pending):
            if len(row["content_md"]) + 230 > budget:
                break
            selected.append(row)
            budget -= len(row["content_md"]) + 230
            if len(selected) == 16:
                break
        if not selected:
            return [], {}
        candidates = {}
        budget = 6000
        def score(title,content,dates):
            return max(relevance(row["content_md"],title+" "+content+" "+dates)
                       for row in selected)
        for card in iter_verified_cards(conn,scorer=score):
            cost = len(card["title"]) + len(card["content_md"]) + 200
            if cost > budget:
                continue
            candidates[card["chunk_id"]] = card
            budget -= cost
            if len(candidates) == 8:
                break
        return selected, candidates


def _revalidate_recall(item, expected_sources, expected_card):
    """Read fresh snapshots immediately before returning selected text."""
    from core.diary.manager import get_memory_diary_sources, valid_original_sources
    with closing(get_conn()) as conn:
        rows = get_memory_diary_sources(conn=conn, ids=expected_sources)
        actual = {str(row["id"]): diary_digest(row) for row in rows}
        if actual != expected_sources:
            return False
        if expected_card is not None:
            row = conn.execute(_card_query()+" AND c.chunk_id=?",(item["id"],)).fetchone()
            checked = _validate_card(conn,row,actual) if row is not None else None
            if (checked is None or card_digest(checked)!=expected_card or
                    checked["sources"] != expected_sources):
                return False
        return all(valid_original_sources(row,conn,remember=True) for row in rows)


def search_autobiography(query, *, seen=None, limit=3):
    """Private caller only. Bounded results; no provider call or third vector index.

    A card must have exact source revisions. Raw diary records (including archived)
    are explicitly marked as notes, not verified claims. Legacy ungrounded
    cards/notes remain stored for owner inspection, not automatically recalled.
    SQLite ranks rows; only candidates are materialized and source-checked.
    """
    from core.diary.manager import get_memory_diary_sources,iter_memory_diary_sources
    seen = seen if seen is not None else set()
    limit = min(3,max(0,limit))
    _ensure_table()
    candidates = []
    used = set(seen)
    def select(item, sources, card=None):
        keys = {f"eternal:{item['kind']}:{item['id']}", *(
                f"eternal:diary:{cid}" for cid in sources)}
        if keys & used:
            return
        used.update(keys)
        candidates.append((item,sources,card,keys))
    with closing(get_conn()) as conn:
        def score(title,content,dates):
            return relevance(query,title+" "+content+" "+dates)
        for card in iter_verified_cards(conn,scorer=score):
            if len(candidates)>=limit:
                break
            source_ids = list(card["sources"])
            originals = get_memory_diary_sources(conn=conn,ids=source_ids)
            if not originals or {str(r["id"]):diary_digest(r) for r in originals} != card["sources"]:
                continue
            recorded = sorted(row.get("recorded_local_at") or local_iso(row["created_at"]) for row in originals)
            select({"kind":"eternal","id":card["chunk_id"],"title":card["title"][:160],
                    "content":card["content_md"][:600],"event_start":card["event_start"],
                    "event_end":card["event_end"],"recorded_at":recorded[0],"recorded_until":recorded[-1],
                    "consolidated_at":local_iso(card["created_at"]),"updated_at":local_iso(card["updated_at"]),
                    # Full provenance stays local. A bounded list suffices for the model.
                    "source_ids":source_ids[:8],"source_count":len(source_ids)},
                   card["sources"],card_digest(card))
        for row in iter_memory_diary_sources(conn=conn,query=query):
            if len(candidates)>=limit:
                break
            cid=str(row["id"])
            select({"kind":"diary","id":cid,"title":"Личная запись",
                    "content":row["content_md"][:600],"event_start":None,"event_end":None,
                    "recorded_at":row.get("recorded_local_at") or local_iso(row["created_at"]),
                    "updated_at":local_iso(row["updated_at"]),"source_ids":[cid]},
                   {cid:diary_digest(row)})
    results=[]
    for item,sources,expected_card,keys in candidates:
        if _revalidate_recall(item,sources,expected_card):
            seen.update(keys)
            results.append(item)
    return results
