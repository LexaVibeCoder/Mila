"""Resumable post-commit embedding work, never executed inside the sleep transaction."""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import closing

from config import settings
from core import db
from core.events import ConversationKey
from core.groups import attention, audience, budget, recall
from core.groups.policy import policy_for


def install(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_index_jobs (
            chat_id TEXT NOT NULL, topic_id TEXT NOT NULL, kind TEXT NOT NULL, item_id TEXT NOT NULL,
            version INTEGER NOT NULL, policy TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            retry_at REAL NOT NULL DEFAULT 0, PRIMARY KEY(chat_id,topic_id,kind,item_id)
        );
        CREATE INDEX IF NOT EXISTS idx_index_ready ON group_index_jobs(retry_at);
    """)


def enqueue(conn, policy, kind, key, version):
    if not policy.permits("embeddings"):
        return
    conn.execute("""
        INSERT INTO group_index_jobs(chat_id,topic_id,kind,item_id,version,policy) VALUES(?,?,?,?,?,?)
        ON CONFLICT(chat_id,topic_id,kind,item_id) DO UPDATE SET
            version=excluded.version,policy=excluded.policy,attempts=0,retry_at=0
        WHERE group_index_jobs.version!=excluded.version OR group_index_jobs.policy!=excluded.policy
    """, (*policy.key.ids, kind, key, version, policy.version))


def schedule(conn, policy, episode):
    if not policy.permits("embeddings"):
        return
    for row in episode.rows:
        source = audience.source(conn, episode.key, *row.ref)
        if source:
            enqueue(conn, policy, "message", source["chunk_id"], row.version)
        for item in conn.execute("""
            SELECT DISTINCT item_kind,item_id,item_version FROM memory_evidence WHERE chat_id=? AND topic_id=?
            AND message_id=? AND source_version=? AND item_kind IN ('fact','portrait') AND revoked=0
        """, (*episode.key.ids, *row.ref)):
            enqueue(conn, policy, *item)


def _drop(conn, job):
    conn.execute("DELETE FROM group_index_jobs WHERE rowid=? AND version=? AND policy=? AND attempts=?",
                 (job["rowid"], job["version"], job["policy"], job["attempts"]))


def _ready(conn, job, policy):
    if (not policy or not policy.permits("embeddings") or job["policy"] != policy.version
            or not policy.current(conn=conn)):
        return None
    pair = recall.resolve(conn, audience.Audience(policy), job["kind"], job["item_id"])
    if pair and pair[1] == job["version"]:
        return pair[0]["text"]


def _claim(now):
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT chat_id,topic_id FROM group_index_jobs WHERE retry_at<=? "
                           "ORDER BY retry_at,rowid LIMIT 1", (now,)).fetchone()
        if not row:
            return None, []
        key = ConversationKey(*row)
        policy = policy_for(key, conn=conn)
        jobs = conn.execute("""
            SELECT rowid,* FROM group_index_jobs WHERE chat_id=? AND topic_id=? AND retry_at<=?
            ORDER BY retry_at,rowid LIMIT 16
        """, (*key.ids, now)).fetchall()
        batch = []
        for job in jobs:
            text = _ready(conn, job, policy)
            if not text:
                _drop(conn, job)
                continue
            current = conn.execute("""
                UPDATE group_index_jobs SET attempts=attempts+1,retry_at=?
                WHERE rowid=? RETURNING rowid,*
            """, (now+min(3600, 60 * 2**min(6, job["attempts"])), job["rowid"])).fetchone()
            batch.append((current, text))
        return policy, batch


async def step(*, now=None):
    """Lease jobs briefly. Unfinished work naturally becomes eligible again after a crash."""
    if not attention.awake():
        return 0
    policy, batch = _claim(time.time() if now is None else now)
    if not batch:
        return 0
    model = settings.EMBED_MODEL

    async def request(usage):
        with closing(db.get_conn()) as conn:
            if not all(_ready(conn, r, policy) == text for r, text in batch):
                raise budget.CallDenied("cancelled")
        return await recall.embed([text for _, text in batch], usage)

    try:
        vectors = await budget.call(policy, "embeddings", request, timeout=15)
    except budget.CallDenied:
        return 0
    applied = 0
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        for (job, text), vector in zip(batch, vectors, strict=True):
            if (model == settings.EMBED_MODEL and _ready(conn, job, policy) == text and
                    conn.execute("SELECT 1 FROM group_index_jobs WHERE rowid=? AND attempts=?",
                                 (job["rowid"], job["attempts"])).fetchone()):
                conn.execute("INSERT OR REPLACE INTO group_vectors VALUES(?,?,?,?,?,?,?)",
                             (*policy.key.ids, job["kind"], job["item_id"], job["version"],
                              model, vector.tobytes()))
                applied += 1
            _drop(conn, job)
    return applied


async def run(controller):
    while not controller.stopped:
        try:
            if await step():
                await asyncio.sleep(.2)
                continue
        except Exception as exc:
            logging.getLogger(__name__).error("Embedding jobs deferred (%s)", type(exc).__name__)
        await asyncio.sleep(15)
