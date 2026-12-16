"""Audience-bound recall. Cache identities only and resolve them again after ranking."""
from __future__ import annotations

import hashlib
import re
from collections import OrderedDict
from contextlib import closing
from datetime import datetime

import faiss
import httpx
import numpy as np

from config import normalize_api_base, settings
from core import db
from core.groups import audience, budget
from core.groups.tokens import shorten
from core.local_time import local_zone

KINDS = {"facts": "fact", "portraits": "portrait", "messages": "message"}
MAX_CANDIDATES = 256
MAX_HITS = 5


def install(conn):
    """Private FAISS snapshots never include these optional group vectors."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_vectors (
            chat_id TEXT NOT NULL, topic_id TEXT NOT NULL, kind TEXT NOT NULL,
            item_id TEXT NOT NULL, version INTEGER NOT NULL, model TEXT NOT NULL, embedding BLOB NOT NULL,
            PRIMARY KEY(chat_id, topic_id, kind, item_id)
        );
    """)


async def embed(texts, usage):
    """One explicitly budgeted embedding request without logging input or retrying."""
    async with httpx.AsyncClient(timeout=12) as client:
        response = await client.post(normalize_api_base(settings.EMBED_API_BASE).rstrip("/") + "/embeddings",
            json={"model": settings.EMBED_MODEL, "input": texts},
            headers={"Authorization": f"Bearer {settings.EMBED_API_KEY}"})
        response.raise_for_status()
        data = response.json()
        usage(data.get("usage") or {})
        rows = sorted(data["data"], key=lambda row: row["index"])
        values = np.asarray([row["embedding"] for row in rows], dtype=np.float32)
        if ([row["index"] for row in rows] != list(range(len(texts))) or
                values.shape != (len(texts), settings.EMBED_DIM) or not np.isfinite(values).all()):
            raise budget.CallDenied("invalid_response")
        return values


def _fields(kind):
    if kind == "fact":
        return "memories", "mem_id", "content", "revision"
    if kind == "message":
        return "group_message_meta JOIN chunks USING(chunk_id)", "chunk_id", "content", "version"
    return "group_items", "id", "body", "version"


def resolve(conn, target, kind, item_id):
    """Use SQL as the source of truth even when a stale vector still exists."""
    if not audience.allowed(conn, target, kind, item_id):
        return None
    table, key, content, version = _fields(kind)
    row = conn.execute(f"SELECT {content},{version} FROM {table} WHERE {key}=?", (item_id,)).fetchone()
    if not row:
        return None
    if kind == "message":
        author, sent, forwarded, quoted = conn.execute("""
            SELECT author_id,sent,forwarded,quoted FROM group_message_meta WHERE chunk_id=?
        """, (item_id,)).fetchone()
    else:
        author = conn.execute(f"SELECT {'user_id' if kind == 'fact' else 'subject'} FROM {table} WHERE {key}=?",
                              (item_id,)).fetchone()[0]
    person = conn.execute("""
        SELECT public_name FROM chat_members WHERE chat_id=? AND user_id=?
    """, (target.policy.key.chat_id, author)).fetchone()
    output = {"text": shorten(row[0], 500), "author": shorten(person[0] if person and person[0] else "участник", 60)}
    if kind == "message":
        output.update(at=datetime.fromtimestamp(sent, local_zone()).isoformat(timespec="minutes"),
                      forwarded=bool(forwarded), quoted=bool(quoted))
    return output, row[1]


def _keyword(conn, target, kind, query):
    """Start from evidence in scope, never a global top five."""
    words = list(dict.fromkeys(re.findall(r"\w+", query.casefold())))[:12]
    if not words:
        return []
    if kind == "message":
        rows = conn.execute("""
            SELECT m.chunk_id,c.content FROM group_message_meta m JOIN chunks c USING(chunk_id)
            WHERE m.chat_id=? AND m.topic_id=? ORDER BY m.read_seq DESC LIMIT 2000
        """, target.policy.key.ids)
    else:
        table, key, content, _ = _fields(kind)
        rows = conn.execute(f"""
            SELECT DISTINCT t.{key},t.{content} FROM memory_evidence e JOIN {table} t ON t.{key}=e.item_id
            WHERE e.item_kind=? AND (e.scope='public' OR (e.chat_id=? AND e.topic_id=?))
            AND e.revoked=0 ORDER BY e.rowid DESC LIMIT 2000
        """, (kind, *target.policy.key.ids))
    scored = [(sum(term in text.casefold() for term in words), key) for key, text in rows if text]
    return [key for score, key in sorted(scored, key=lambda pair: -pair[0]) if score][:MAX_CANDIDATES]


def _index(conn, policy, kind):
    items = list(conn.execute("""
        SELECT item_id,embedding,version FROM group_vectors WHERE chat_id=? AND topic_id=? AND kind=? AND model=?
        ORDER BY rowid DESC LIMIT 2000
    """, (*policy.key.ids, kind, settings.EMBED_MODEL)))
    rows = [(key, np.frombuffer(blob, dtype=np.float32), version) for key, blob, version in items
            if len(blob) == settings.EMBED_DIM * 4]
    if not rows:
        return None
    index = faiss.IndexFlatL2(settings.EMBED_DIM)
    index.add(np.stack([v for _, v, _ in rows]))
    return index, [(key, version) for key, _, version in rows]


def expand(conn, target, kind, vector, index, identities):
    """Increase k when revoked or outdated near neighbours occupy the first page."""
    limit = min(MAX_CANDIDATES, len(identities))
    k = min(8, limit)
    while k:
        _, ids = index.search(np.asarray(vector, dtype=np.float32).reshape(1, -1), k)
        found = []
        for pos in ids[0]:
            if 0 <= pos < len(identities):
                item, version = identities[pos]
                resolved = resolve(conn, target, kind, item)
                if resolved and resolved[1] == version:
                    found.append(item)
        if len(found) >= MAX_HITS or k == limit:
            return found
        k = min(k*2, limit)
    return []


class Recall:
    """One process-local bounded cache. No model can set its audience or request a new one."""

    def __init__(self):
        self.cache = OrderedDict()

    async def find(self, target, source, query, *, ranker=None):
        """Return validated (item kind, internal key, sanitized preview) triples."""
        kind = KINDS.get(source)
        policy = target.policy
        if not kind or not policy or not query.strip() or len(query) > 250:
            return []
        with closing(db.get_conn()) as conn:
            if not target.current(conn):
                return []
            key = (db.DB_PATH, target.cache_key(conn), source, hashlib.sha256(query.encode()).digest())
            ids = self.cache.get(key)
            if ids is None:
                ids = _keyword(conn, target, kind, query)
                local = _index(conn, policy, kind) if policy.permits("embeddings") else None
            else:
                local = None
        if local:
            try:
                vector = await budget.call(policy, "embeddings", lambda usage: embed([query], usage), timeout=12)
                with closing(db.get_conn()) as conn:
                    ids = list(dict.fromkeys([*expand(conn, target, kind, vector[0], *local), *ids]))
            except budget.CallDenied:
                pass
        self.cache[key] = tuple(ids[:MAX_CANDIDATES])
        if len(self.cache) > 128:
            self.cache.popitem(last=False)
        ready = {}
        with closing(db.get_conn()) as conn:
            for item in ids:
                if value := resolve(conn, target, kind, item):
                    ready[item] = value
                    if len(ready) == 12:
                        break
        if ready and policy.permits("reranker"):
            if ranker is None:
                from core.llm.reranker import reranker as ranker
            async def rank(usage):
                usage({"cost": 0})  # The installed BGE ranker runs locally.
                docs = [value[0]["text"] for value in ready.values()]
                return await ranker.rerank(query, docs)
            try:
                ranked = await budget.call(policy, "reranker", rank, timeout=10)
                scores = dict(ranked)
                ids = sorted(ready, key=lambda item: -scores.get(ready[item][0]["text"], -1))
            except budget.CallDenied:
                pass
        result = []
        with closing(db.get_conn()) as conn:
            for item in ids:
                if item in ready and resolve(conn, target, kind, item) == ready[item]:
                    result.append((kind, item, ready[item][0]))
                    if len(result) == MAX_HITS:
                        break
        return result
