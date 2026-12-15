"""Publish prepared group results on the same connection as sleep's applied flags."""
from __future__ import annotations

import json
import time

from core import db
from core.events import ConversationKey
from core.groups import community, facts, indexing, plans, portraits, reflection, summaries
from core.groups.policy import policy_for


def _cards(conn, session):
    return {r[0] for r in conn.execute("""
        SELECT s.user_id FROM group_night_cards s JOIN users u USING(user_id)
        WHERE s.session=? AND s.version=u.card_version AND u.relationship_type!='blocked'
    """, (session,))}


def _fragment(conn, session, payload, permitted, now):
    desc = payload["fragment"]
    restored = reflection.restore(conn, session, desc)
    if not restored:
        return
    policy, episode = restored
    old = conn.execute("SELECT version,status FROM group_episodes WHERE id=?", (episode.id,)).fetchone()
    if desc["version"]:
        if not old or old["version"] != desc["version"] or old["status"] != "published":
            return
    elif old and old["status"] == "published":
        return
    version = desc["version"] or (old["version"]+1 if old else 1)

    def done(task):
        return reflection.done(conn, episode.key, task, episode.id, version)

    def finish(task):
        reflection.finish(conn, episode.key, task, episode.id, version)

    published = bool(desc["version"])
    if "summary" in payload:
        summary = summaries.Summary.model_validate(payload["summary"])
        if not published:
            published = summaries.publish(conn, policy, episode, summary, now=now)
            if not published:
                return
        finish("summary")
        if not done("plans") and plans.publish(conn, policy, episode, summary, now=now):
            finish("plans")
    fact_ids = {}
    if "facts" in payload and not done("facts"):
        complete = True
        for i, raw in enumerate(payload["facts"], 1):
            candidate = facts.Candidate.model_validate(raw)
            uid = episode.people.get(candidate.subject_ref)
            if uid not in permitted:
                complete = False
                continue
            mid = facts.publish(conn, policy, episode, candidate, payload["prior"], now=now)
            if mid:
                fact_ids[f"c{i}"] = mid
        if complete:
            finish("facts")
    if published and "portraits" in payload and not done("portraits"):
        if portraits.publish(conn, policy, episode, payload["portraits"], fact_ids, permitted, now=now):
            finish("portraits")
    indexing.schedule(conn, policy, episode)


def _classify(conn, payload, now):
    group = payload["group"]
    for entry in group["entries"].values():
        if not conn.execute("SELECT 1 FROM group_episodes WHERE id=? AND status='published'",
                            (entry["id"],)).fetchone():
            return
    verdict = community.Verdict.model_validate(payload["verdict"])
    if community.publish(conn, group, verdict, payload["night"], now=now):
        for topic in group["topics"]:
            reflection.finish(conn, ConversationKey(group["chat"], topic), "classification",
                              group["chat"], group["version"]+1)


def _merge_twin(conn, mid):
    """Only on commit, attach exact independent proofs to a newly staged private fact."""
    item = conn.execute("""
        SELECT * FROM memories WHERE mem_id=? AND private_origin=1 AND manually_edited=0
        AND fact_status='current' AND (type='fact' OR type IS NULL)
    """, (mid,)).fetchone()
    if not item or item["confidence_source"] == "manual":
        return
    for other in conn.execute("""
        SELECT mem_id,content,revision FROM memories WHERE user_id=? AND private_origin=0
        AND manually_edited=0 AND fact_status='current' AND confidence_source='group'
    """, (item["user_id"],)).fetchall():
        if db._memory_key(other["content"]) != db._memory_key(item["content"]):
            continue
        old_id = other["mem_id"]
        conn.execute("""
            UPDATE memory_evidence SET item_id=?,item_version=? WHERE item_kind='fact'
            AND item_id=? AND item_version=?
        """, (mid, item["revision"], old_id, other["revision"]))
        conn.execute("""
            UPDATE OR REPLACE group_portrait_inputs SET mem_id=?,revision=? WHERE mem_id=? AND revision=?
        """, (mid, item["revision"], old_id, other["revision"]))
        conn.execute("UPDATE memories SET replaces_id=? WHERE replaces_id=?", (mid, old_id))
        conn.execute("DELETE FROM group_vectors WHERE kind='fact' AND item_id=?", (old_id,))
        conn.execute("DELETE FROM group_index_jobs WHERE kind='fact' AND item_id=?", (old_id,))
        conn.execute("DELETE FROM memories WHERE mem_id=?", (old_id,))
        for key in conn.execute("""
            SELECT DISTINCT chat_id,topic_id FROM memory_evidence
            WHERE item_kind='fact' AND item_id=? AND revoked=0
        """, (mid,)):
            if policy := policy_for(ConversationKey(*key), conn=conn):
                indexing.enqueue(conn, policy, "fact", mid, item["revision"])


def apply(conn, rows):
    """Validate all card clocks before our own inserts advance any of them."""
    now = time.time()
    sessions = {}
    for row in rows:
        if row["target_table"] == reflection.TABLE:
            if json.loads(row["payload"]).get("retired"):
                continue
            session = row["session_id"]
            if session not in sessions:
                sessions[session] = _cards(conn, session)
            if row["operation_type"] == "fragment":
                _fragment(conn, session, json.loads(row["payload"]), sessions[session], now)
            elif row["operation_type"] != "classification":
                raise ValueError("Unknown group staging operation")
    for row in rows:
        if row["target_table"] == reflection.TABLE:
            if row["operation_type"] == "classification" and not json.loads(row["payload"]).get("retired"):
                _classify(conn, json.loads(row["payload"]), now)
            # Retain the operation marker for crash recovery, never a second copy of group claims.
            conn.execute("UPDATE sleep_transaction_staging SET payload='{}' WHERE id=?", (row["id"],))
        elif row["target_table"] == "memories" and row["operation_type"] == "insert":
            _merge_twin(conn, row["target_id"])
