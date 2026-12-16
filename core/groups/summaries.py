"""Verify extracted episode outcomes before atomically moving a fragment out of the hot set."""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from typing import Literal

from pydantic import Field

from core import db
from core.events import ConversationKey
from core.groups import analysis, attention, audience, budget, episodes
from core.groups.policy import policy_for
from core.groups.tokens import encoded
from core.local_time import local_zone


class Finding(analysis.Strict):
    kind: Literal["topic", "proposal", "decision", "rejected", "open", "promise", "cancelled",
                  "completed", "boundary", "invitation", "mila_role"]
    by: str
    text: str = Field(min_length=1, max_length=360)
    evidence: list[str] = Field(min_length=1, max_length=12)
    date: str | None = None
    updates: str | None = None


class Summary(analysis.Strict):
    items: list[Finding] = Field(max_length=10)


def install(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_episode_retry (
            chat_id TEXT NOT NULL, topic_id TEXT NOT NULL, episode_id TEXT PRIMARY KEY,
            reason TEXT NOT NULL, retry_at REAL NOT NULL
        );
    """)


def check(episode, summary):
    """Reject bad local IDs, non-author citations, ungrounded dates and lost negations."""
    for item in summary.items:
        who = episode.people.get(item.by)
        rows = [episode.sources.get(ref) for ref in item.evidence]
        if (not who or not item.text.strip() or not all(rows) or not any(r in episode.rows for r in rows)
                or any(r.author != who for r in rows) or item.kind == "mila_role" and not all(r.own for r in rows)):
            raise ValueError("invalid_reference")
        text = " ".join(r.text for r in rows).casefold()
        if item.updates:
            previous = episode.sources.get(item.updates)
            if not previous or int(previous.mid) >= min(int(r.mid) for r in rows):
                raise ValueError("invalid_predecessor")
        if analysis.negative(text) and not analysis.negative(item.text) and item.kind not in ("rejected", "cancelled"):
            raise ValueError("negation_lost")
        if item.date:
            day = date.fromisoformat(item.date)
            if day == date.max:
                raise ValueError("invalid_date")
            anchor = datetime.fromtimestamp(rows[0].sent, local_zone()).date()
            if "завтра" in text and day != anchor + timedelta(days=1):
                raise ValueError("invalid_date")
            if "сегодня" in text and day != anchor:
                raise ValueError("invalid_date")
    return summary


async def extract(policy, episode, *, night=False):
    """Do the expensive work with no SQLite transaction open."""
    result = await analysis.ask(policy, "summary", episode.packet(), Summary, night=night,
                                check=lambda c: analysis.valid(c, policy, episode))
    check(episode, result)
    approved = await analysis.verify(policy, episode, [i.model_dump() for i in result.items], night=night)
    if len(approved) != len(result.items):
        raise budget.CallDenied("verification_failed")
    return result


def publish(conn, policy, episode, summary, *, now=None):
    """Publish once on the caller's connection. No I/O other than SQL."""
    now = time.time() if now is None else now
    key = episode.key
    if not analysis.valid(conn, policy, episode):
        return False
    check(episode, summary)
    if conn.execute("SELECT 1 FROM group_episodes WHERE id=? AND status='published'", (episode.id,)).fetchone():
        return True
    if any(conn.execute("""
          SELECT 1 FROM group_episode_sources WHERE chat_id=? AND message_id=? AND version=? AND covered=1
    """, (key.chat_id, *r.ref)).fetchone() for r in episode.rows):
        return False
    conn.execute("""
        INSERT INTO group_episodes VALUES(?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET status='published',version=version+1,published=excluded.published
    """, (episode.id, *key.ids, 1, min(r.sent for r in episode.rows), max(r.sent for r in episode.rows),
          episode.previous, episode.gap, "published", encoded(episode.people), now))
    conn.execute("DELETE FROM group_episode_sources WHERE episode_id=?", (episode.id,))
    conn.executemany("INSERT INTO group_episode_sources VALUES(?,?,?,?,?,?,?)", (
        (episode.id, *key.ids, *r.ref, i, r in episode.rows) for i, r in enumerate(episode.sources.values())))
    version = conn.execute("SELECT version FROM group_episodes WHERE id=?", (episode.id,)).fetchone()[0]
    for i, item in enumerate(summary.items):
        item_id = f"{episode.id}.{version}.{i}"
        conn.execute("""
            INSERT INTO group_items(id,kind,version,body,created,status,episode_id)
            VALUES(?,'summary',?,?,?,'current',?)
        """, (item_id, version, encoded(item.model_dump()), now, episode.id))
        audience.prove(conn, "summary", item_id, version, key, [episode.sources[x].ref for x in item.evidence],
                       scope="topic")
    conn.execute("DELETE FROM group_episode_retry WHERE episode_id=?", (episode.id,))
    return True


async def compress(policy, episode):
    """Daytime failures preserve every original and the previous coverage boundary."""
    try:
        summary = await extract(policy, episode)
    except (ValueError, budget.CallDenied) as exc:
        reason = exc.code if isinstance(exc, budget.CallDenied) else "invalid_response"
        with closing(db.get_conn()) as conn, conn:
            if policy.current(conn=conn):
                conn.execute("INSERT OR REPLACE INTO group_episode_retry VALUES(?,?,?,?,?)",
                             (*episode.key.ids, episode.id, reason, time.time()+900))
        return False
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not attention.awake():
            return False
        return publish(conn, policy, episode, summary)


def due():
    """Choose one eligible fragment per configured topic per pass."""
    with closing(db.get_conn()) as conn:
        keys = conn.execute("""
            SELECT m.chat_id,m.topic_id FROM group_message_meta m JOIN chunks c USING(chunk_id)
            WHERE NOT EXISTS (SELECT 1 FROM group_episode_sources s WHERE s.chat_id=m.chat_id
                AND s.message_id=m.message_id AND s.version=m.version AND s.covered=1)
            GROUP BY m.chat_id,m.topic_id HAVING sum(c.token_count)>?
        """, (episodes.HOT_LIMIT,)).fetchall()
        for row in keys:
            key = ConversationKey(*row)
            policy = policy_for(key, conn=conn)
            if not policy or not policy.active or not policy.permits("main"):
                continue
            for episode in episodes.plan(conn, key):
                if not conn.execute("SELECT 1 FROM group_episode_retry WHERE episode_id=? AND retry_at>?",
                                    (episode.id, time.time())).fetchone():
                    yield policy, episode
                    break


async def run(controller):
    """One bounded daytime worker. Sleep owns the same sources after the sleep fence."""
    while not controller.stopped:
        try:
            if attention.awake():
                for policy, episode in await asyncio.to_thread(lambda: list(due())):
                    if controller.stopped or not attention.awake():
                        break
                    await compress(policy, episode)
        except Exception as exc:
            logging.getLogger(__name__).error("Group compression deferred (%s)", type(exc).__name__)
        await asyncio.sleep(60)
