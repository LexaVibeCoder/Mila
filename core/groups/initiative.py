"""One autonomous opportunity after group activity, through the existing notice gateway.

Only fresh observed originals schedule a quiet opportunity. The marker is claimed
before any model or Telegram request, so silence, failures, and restarts never
replay it; another genuine incoming event starts a new quiet period.
"""
from __future__ import annotations

import asyncio
import time
from contextlib import closing

from core import db
from core.events import ConversationKey
from core.groups import audience, community, inbox
from core.groups.policy import group_defaults, policy_for

QUIET_AGE = 30 * 60
MAX_AGE = 90 * 60
CONTEXT_AGE = 30 * 60
CHECK_INTERVAL = 60
ROUTE_TIMEOUT = 8
# Delayed history sync is not an invitation to start a new conversation.
MAX_ARRIVAL_DELAY = 120


def install(conn):
    """One version-bound marker per observed topic, removed with group data."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS group_quiet_opportunities (
            chat_id TEXT NOT NULL, topic_id TEXT NOT NULL, seq INTEGER NOT NULL,
            policy_version TEXT NOT NULL, claimed INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(chat_id, topic_id),
            FOREIGN KEY(chat_id, topic_id) REFERENCES group_topics(chat_id, topic_id) ON DELETE CASCADE
        )
    """)


def _original(conn, policy, event):
    return (event.candidate and not event.forwarded and not event.quoted and
            bool(event.text.strip()) and abs(event.received - event.sent) <= MAX_ARRIVAL_DELAY and
            audience.member(conn, event.key.chat_id, event.author_id) and
            audience.permits_original(conn, policy, event))


def _rest(conn):
    """A quiet group must not interrupt private work, sleep or another visit."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='presence_state'").fetchone():
        return True
    row = conn.execute("SELECT state FROM presence_state WHERE id=1").fetchone()
    return row is None or row[0] == "rest"


def _allowed(conn, policy):
    return (policy is not None and policy.active and policy.permits("main") and
            community.effective(conn, policy)[1])


def remember(conn, event):
    """Called on actual admitted incoming activity, never on a history sweep."""
    policy = policy_for(event.key, conn=conn)
    if not _allowed(conn, policy) or not _original(conn, policy, event):
        return
    conn.execute("""
        INSERT INTO group_quiet_opportunities(chat_id,topic_id,seq,policy_version,claimed)
        VALUES(?,?,?,?,0) ON CONFLICT(chat_id,topic_id) DO UPDATE SET
            seq=excluded.seq, policy_version=excluded.policy_version, claimed=0
        WHERE excluded.seq>group_quiet_opportunities.seq
    """, (*event.key.ids, event.seq, policy.version))


def recent(conn, policy, event):
    """A very small tail of verified originals already present in this topic."""
    return [row for row in inbox.timeline(conn, event.key, through=event.seq - 1,
                                         before_id=event.message_id, limit=8)
            if 0 <= event.sent - row.sent <= CONTEXT_AGE and _original(conn, policy, row)][-2:]


def _eligible(conn, policy, event, now):
    return (_rest(conn) and _allowed(conn, policy) and
            QUIET_AGE <= now - event.received < MAX_AGE and
            inbox.boundary(conn, event.key) == event.seq and
            _original(conn, policy, event) and bool(recent(conn, policy, event)))


def current(conn, policy, event, *, now=None):
    """Validate on selection and immediately before every existing gateway effect."""
    now = time.time() if now is None else now
    return (policy.current(conn=conn) and _eligible(conn, policy, event, now) and
            bool(conn.execute("""
                SELECT 1 FROM group_quiet_opportunities WHERE chat_id=? AND topic_id=?
                AND seq=? AND policy_version=? AND claimed=1
            """, (*event.key.ids, event.seq, policy.version)).fetchone()))


def _claim(now):
    """Spend one fresh opportunity, not a budget token or message quota."""
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not _rest(conn):
            return None
        rows = conn.execute("""
            SELECT q.*,i.message_id FROM group_quiet_opportunities q
            JOIN group_inbox i ON i.seq=q.seq AND i.chat_id=q.chat_id AND i.topic_id=q.topic_id
            JOIN group_access g ON g.chat_id=q.chat_id AND g.mode='active'
            WHERE NOT q.claimed AND i.received<=? AND i.received>?
            ORDER BY i.received, q.chat_id, q.topic_id LIMIT 32
        """, (now-QUIET_AGE, now-MAX_AGE)).fetchall()
        for row in rows:
            key = ConversationKey(row["chat_id"], row["topic_id"])
            policy = policy_for(key, conn=conn)
            event = inbox.message(conn, key, row["message_id"])
            # Even aborted attempts don't revisit unchanged old context.
            conn.execute("UPDATE group_quiet_opportunities SET claimed=1 WHERE chat_id=? AND topic_id=?",
                         key.ids)
            if (event and policy and row["policy_version"] == policy.version and
                    _eligible(conn, policy, event, now)):
                return policy, event
    return None


async def review(controller, *, now=None):
    """Offer at most one quiet opportunity while genuinely at rest; never send here."""
    from core.groups import attention, roster
    from core.tools.executor import group_speech_allowed

    defaults, _ = group_defaults()
    if (controller.stopped or defaults.mode != "active" or not defaults.external or
            controller.notices.routes or not attention.awake() or not group_speech_allowed()):
        return False
    claim = _claim(time.time() if now is None else now)
    if not claim:
        return False
    policy, event = claim
    try:
        # The account has one selector. A slow Telegram route lookup must not
        # suspend ordinary notifications indefinitely.
        async with asyncio.timeout(ROUTE_TIMEOUT):
            route = await roster.resolve_route(controller.bot.app, policy.key)
    except TimeoutError:
        return False
    if not route or not route.can_send or route.key != policy.key or controller.notices.routes:
        return False
    signal = attention.Signal(policy, route, event, "quiet_initiative")
    if not signal.valid(controller):
        return False
    controller.record(signal, "community", "quiet_initiative")
    controller.notify(signal)
    return True
