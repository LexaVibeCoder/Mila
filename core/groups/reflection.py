"""A read-version snapshot and independently resumable preparation for each sleep."""
from __future__ import annotations

import asyncio
import time
from contextlib import closing
from datetime import timedelta

from core import db
from core.events import ConversationKey
from core.groups import analysis, audience, budget, community, episodes, facts, plans, portraits, summaries
from core.groups.policy import policy_for
from core.groups.schema import add_columns
from core.local_time import now_local

TABLE = "group_reflection"
RETRYABLE = (ValueError, budget.CallDenied)


def install(conn):
    add_columns(conn, "users", card_version="INTEGER NOT NULL DEFAULT 1")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_night (
            session TEXT PRIMARY KEY, started REAL NOT NULL, night TEXT NOT NULL, max_seq INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS group_night_topics (
            session TEXT NOT NULL REFERENCES group_night(session) ON DELETE CASCADE,
            chat_id TEXT NOT NULL, topic_id TEXT NOT NULL, policy TEXT NOT NULL, through INTEGER NOT NULL,
            PRIMARY KEY(session, chat_id, topic_id)
        );
        CREATE TABLE IF NOT EXISTS group_night_sources (
            session TEXT NOT NULL, chat_id TEXT NOT NULL, topic_id TEXT NOT NULL, message_id TEXT NOT NULL,
            version INTEGER NOT NULL, read_seq INTEGER NOT NULL, chunk_id TEXT NOT NULL,
            PRIMARY KEY(session,chat_id,message_id),
            FOREIGN KEY(session,chat_id,topic_id) REFERENCES group_night_topics(session,chat_id,topic_id)
                ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_night_source ON group_night_sources(session,chunk_id);
        CREATE TABLE IF NOT EXISTS group_night_cards (
            session TEXT NOT NULL REFERENCES group_night(session) ON DELETE CASCADE,
            user_id TEXT NOT NULL, version INTEGER NOT NULL, manual INTEGER NOT NULL,
            PRIMARY KEY(session,user_id)
        );
        CREATE TABLE IF NOT EXISTS group_progress (
            chat_id TEXT NOT NULL, topic_id TEXT NOT NULL, task TEXT NOT NULL,
            item_id TEXT NOT NULL, version INTEGER NOT NULL, finished REAL NOT NULL,
            PRIMARY KEY(chat_id,topic_id,task,item_id)
        );
        CREATE TRIGGER IF NOT EXISTS changed_card AFTER UPDATE OF preferred_name,relationship_type ON users
        WHEN NEW.preferred_name IS NOT OLD.preferred_name OR NEW.relationship_type IS NOT OLD.relationship_type
        BEGIN UPDATE users SET card_version=card_version+1 WHERE user_id=NEW.user_id; END;
        CREATE TRIGGER IF NOT EXISTS manual_attitude AFTER INSERT ON user_attitude_history
        WHEN NEW.changed_by='manual'
        BEGIN UPDATE users SET card_version=card_version+1 WHERE user_id=NEW.user_id; END;
    """)
    for action, ref in [("UPDATE OF content,fact_status,manually_edited", "NEW"), ("INSERT", "NEW"), ("DELETE", "OLD")]:
        conn.execute(f"""
            CREATE TRIGGER IF NOT EXISTS version_card_{action.split()[0]} AFTER {action} ON memories
            BEGIN UPDATE users SET card_version=card_version+1 WHERE user_id={ref}.user_id; END
        """)


def freeze(conn, session):
    """Run inside the awake -> sleeping transaction. The snapshot holds references only."""
    now = now_local()
    through = conn.execute("SELECT coalesce(max(read_seq),0) FROM group_message_meta").fetchone()[0]
    conn.execute("INSERT INTO group_night VALUES(?,?,?,?)",
                 (session, now.timestamp(), (now-timedelta(hours=12)).date().isoformat(), through))
    for chat, topic, high in conn.execute("""
        SELECT chat_id,topic_id,max(read_seq) FROM group_message_meta WHERE service=0 AND redacted=0 GROUP BY chat_id,topic_id
    """).fetchall():
        policy = policy_for(ConversationKey(chat, topic), conn=conn)
        if not policy or not policy.permits("night"):
            continue
        conn.execute("INSERT INTO group_night_topics VALUES(?,?,?,?,?)", (session, chat, topic, policy.version, high))
        conn.execute("""
            INSERT INTO group_night_sources
            SELECT ?,chat_id,topic_id,message_id,version,read_seq,chunk_id FROM group_message_meta m
            WHERE m.chat_id=? AND m.topic_id=? AND m.service=0 AND m.redacted=0 AND m.read_seq<=?
            AND NOT EXISTS (SELECT 1 FROM group_receipts r WHERE r.chat_id=m.chat_id
                AND r.message_id=m.message_id AND (r.deleted OR r.version>m.version))
            AND NOT EXISTS (SELECT 1 FROM users WHERE user_id=m.author_id AND relationship_type='blocked')
        """, (session, chat, topic, high))
    conn.execute("""
        INSERT INTO group_night_cards SELECT DISTINCT ?,u.user_id,u.card_version,
            (SELECT coalesce(max(id),0) FROM user_attitude_history h
              WHERE h.user_id=u.user_id AND h.changed_by='manual')
        FROM group_night_sources s JOIN group_message_meta m USING(chunk_id)
        JOIN users u ON u.user_id=m.author_id WHERE s.session=? AND u.actor_kind='user'
    """, (session, session))


def current_card(conn, session, uid):
    return bool(conn.execute("""
        SELECT 1 FROM group_night_cards s JOIN users u USING(user_id)
        WHERE s.session=? AND s.user_id=? AND s.version=u.card_version AND u.relationship_type!='blocked'
    """, (session, uid)).fetchone())


def include_pair(conn, session, policy, row):
    return current_card(conn, session, row["peer"]) and conn.execute("""
        SELECT count(*) FROM group_night_sources s JOIN group_night_topics t USING(session,chat_id,topic_id)
        WHERE s.session=? AND t.policy=? AND ((s.chunk_id=? AND s.version=?)
          OR (s.chunk_id=? AND s.version=?))
    """, (session, policy.version, row["incoming"], row["in_version"], row["outgoing"], row["out_version"])).fetchone()[0] == 2


def done(conn, key, task, item_id, version):
    return bool(conn.execute("""
        SELECT 1 FROM group_progress WHERE chat_id=? AND topic_id=? AND task=? AND item_id=? AND version=?
    """, (*key.ids, task, item_id, version)).fetchone())


def finish(conn, key, task, item_id, version):
    conn.execute("INSERT OR REPLACE INTO group_progress VALUES(?,?,?,?,?,?)",
                 (*key.ids, task, item_id, version, time.time()))


def describe(episode, policy, version):
    return {"chat": episode.key.chat_id, "topic": episode.key.topic_id, "policy": policy.version,
            "id": episode.id, "version": version, "previous": episode.previous, "gap": episode.gap,
            "rows": [list(r.ref) for r in episode.rows], "nearby": [list(r.ref) for r in episode.nearby]}


def restore(conn, session, description):
    """Rehydrate exact originals. A modified or unseen row invalidates only this unit."""
    key = ConversationKey(description["chat"], description["topic"])
    policy = policy_for(key, conn=conn)
    if not policy or not policy.permits("night") or policy.version != description["policy"]:
        return None
    parts = []
    for field in ("rows", "nearby"):
        restored = []
        for ref in description[field]:
            row = audience.source(conn, key, *ref)
            if not row or not conn.execute("""
                SELECT 1 FROM group_night_sources s JOIN group_night_topics t USING(session,chat_id,topic_id)
                WHERE session=? AND chat_id=? AND topic_id=? AND message_id=? AND version=?
                AND chunk_id=? AND read_seq=? AND policy=?
            """, (session, *key.ids, *ref, row["chunk_id"], row["read_seq"], policy.version)).fetchone():
                return None
            restored.append(episodes.original(row))
        parts.append(tuple(restored))
    episode = episodes.Episode(key, *parts, description["previous"], description["gap"])
    if not episode.rows or episode.id != description["id"] or not analysis.valid(conn, policy, episode):
        return None
    return policy, episode


def _work(conn, session):
    """Covered and uncovered units interleave in read order, without a shared high-water mark."""
    batch = []
    for snap in conn.execute("SELECT * FROM group_night_topics WHERE session=?", (session,)):
        key = ConversationKey(snap["chat_id"], snap["topic_id"])
        policy = policy_for(key, conn=conn)
        if not policy or policy.version != snap["policy"] or not policy.permits("night"):
            continue
        for row in conn.execute("""
            SELECT id,version FROM group_episodes WHERE chat_id=? AND topic_id=? AND status='published'
        """, key.ids):
            if fragment := episodes.stored(conn, row["id"]):
                batch.append((min(r.seq for r in fragment.rows), describe(fragment, policy, row["version"])))
        for fragment in episodes.plan(conn, key, night=True, through=snap["through"], session=session):
            batch.append((min(r.seq for r in fragment.rows), describe(fragment, policy, 0)))
    return [task for _, task in sorted(batch, key=lambda x: x[0])]


def _snapshot(session):
    with closing(db.get_conn()) as conn:
        return _work(conn, session)


async def prepare(session, desc):
    """Independent requests may succeed or be deferred for the same episode."""
    from core.sleep.state import stage_operation
    with closing(db.get_conn()) as conn:
        if not (loaded := restore(conn, session, desc)):
            return None
        policy, episode = loaded
        version = desc["version"] or 1
        summary = plans.load(conn, episode) if desc["version"] else None
        extract = not done(conn, episode.key, "facts", episode.id, version)
        agenda = not done(conn, episode.key, "plans", episode.id, version)
        portrait = not done(conn, episode.key, "portraits", episode.id, version)
        prior = facts.snapshot(conn, policy, episode) if extract else {}
    payload = {"fragment": desc}
    if not desc["version"]:
        try:
            summary = await summaries.extract(policy, episode, night=True)
        except RETRYABLE:
            pass
    if summary is not None and (agenda or not desc["version"]):
        payload["summary"] = summary.model_dump()
    verified = []
    if extract:
        try:
            verified = await facts.extract(policy, episode, prior)
            payload["facts"] = [c.model_dump() for c in verified]
            payload["prior"] = {c.previous_ref: prior[c.previous_ref] for c in verified if c.previous_ref}
        except RETRYABLE:
            pass
    if portrait and summary is not None and (not extract or "facts" in payload):
        try:
            payload["portraits"] = await portraits.propose(policy, episode, summary, verified)
        except RETRYABLE:
            pass
    if len(payload) > 1:
        with closing(db.get_conn()) as conn:
            if not restore(conn, session, desc):
                return None
        stage_operation(session, "fragment", TABLE, episode.id, payload)
    return episode, summary, payload


async def process(session):
    """One bounded sequence of operations, independent of the private-dialogue workers."""
    from core.sleep.state import stage_operation
    with closing(db.get_conn()) as conn:
        clock = conn.execute("SELECT * FROM group_night WHERE session=?", (session,)).fetchone()
        if not clock or not conn.execute("SELECT 1 FROM group_night_topics WHERE session=?", (session,)).fetchone():
            return True, "No enabled group activity"
    work = await asyncio.to_thread(_snapshot, session)
    groups = {}
    ready = 0
    for desc in work:
        result = await prepare(session, desc)
        if not result:
            continue
        episode, summary, payload = result
        if summary is not None:
            groups.setdefault(episode.key.chat_id, []).append((episode, summary))
        ready += int(len(payload) > 1)
        await asyncio.sleep(0)
    for chat, fragments in groups.items():
        with closing(db.get_conn()) as conn:
            group = community.window(conn, chat, fragments, now=clock["started"])
            if not group:
                continue
            policy = policy_for(ConversationKey(chat, next(iter(group["policies"]))), conn=conn)
        try:
            verdict = await community.assess(policy, group)
        except RETRYABLE:
            continue
        # The staged metadata has no copies of the original lines.
        for example in group["data"]["episodes"].values():
            example.pop("lines", None)
        stage_operation(session, "classification", TABLE, chat,
                        {"group": group, "verdict": verdict.model_dump(), "night": clock["night"]})
    return True, f"Group fragments prepared: {ready}/{len(work)}"
