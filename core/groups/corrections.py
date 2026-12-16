"""Operator corrections fork one audience's version without transferring other permissions."""
from __future__ import annotations

import uuid
from contextlib import closing

from core import db
from core.groups import audience, indexing, invalidation
from core.groups.policy import policy_for


def detach_private(conn, mid):
    """Keep independent group evidence when an operator changes or deletes a private fact."""
    if not conn.execute("SELECT 1 FROM memory_evidence WHERE item_kind='fact' AND item_id=? AND revoked=0",
                        (mid,)).fetchone():
        return
    replacement = str(uuid.uuid4())
    conn.execute("""
        INSERT INTO memories(mem_id,user_id,content,type,time,confidence_source,confidence_verified,
                             private_origin,revision,manually_edited,fact_status)
        SELECT ?,user_id,content,type,time,'group',1,0,revision,manually_edited,fact_status
        FROM memories WHERE mem_id=? AND private_origin=1
    """, (replacement, mid))
    for proof, in conn.execute("SELECT DISTINCT proof FROM memory_evidence "
                               "WHERE item_kind='fact' AND item_id=?", (mid,)).fetchall():
        conn.execute("UPDATE memory_evidence SET item_id=?,proof=? WHERE proof=?",
                     (replacement, uuid.uuid4().hex, proof))
    for table in ("group_vectors", "group_index_jobs"):
        conn.execute(f"UPDATE {table} SET item_id=? WHERE item_id=? AND kind='fact'", (replacement, mid))
    conn.execute("UPDATE group_portrait_inputs SET mem_id=? WHERE mem_id=?", (replacement, mid))


def correct(key, mid: str, expected: int, text: str):
    """Replace exactly the supported topic claim and retract its derived portrait points."""
    text = text.strip()
    if not text:
        raise ValueError("empty")
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        policy = policy_for(key, conn=conn)
        row = conn.execute("SELECT * FROM memories WHERE mem_id=? AND revision=? AND fact_status='current'",
                           (mid, expected)).fetchone()
        sources = []
        if (not row or not policy or not audience.allowed(conn, audience.Audience(policy),
                                                         "fact", mid, evidence=sources)):
            raise ValueError("stale")
        proofs = {r["proof"] for r in sources if (r["chat_id"], r["topic_id"]) == key.ids}
        if not proofs:
            raise ValueError("unrelated")
        if text == row["content"]:
            return mid, expected
        # Even if the original had author or public disclosure, the operator's new wording
        # is not a personal disclosure. Its scope is always the selected topic.
        replacement = str(uuid.uuid4())
        conn.execute("""
            INSERT INTO memories(mem_id,user_id,content,type,confidence_source,confidence_verified,
                                 private_origin,revision,manually_edited,replaces_id)
            VALUES(?,?,?,'fact','manual',1,0,?,1,?)
        """, (replacement, row["user_id"], text, expected+1, mid))
        for proof in proofs:
            conn.execute("""
                INSERT INTO memory_evidence(proof,item_kind,item_id,item_version,chat_id,topic_id,message_id,
                    source_version,audience_version,author_id,scope,participants,valid_until,retained)
                SELECT ?,'fact',?,?,chat_id,topic_id,message_id,source_version,audience_version,author_id,
                    'topic','[]',valid_until,retained FROM memory_evidence WHERE proof=?
            """, (uuid.uuid4().hex, replacement, expected+1, proof))
        dependent = conn.execute("""
            SELECT DISTINCT e.proof FROM group_portrait_inputs p JOIN memory_evidence e ON e.item_id=p.item_id
            WHERE e.item_kind='portrait' AND e.chat_id=? AND e.topic_id=? AND p.mem_id=? AND p.revision=?
        """, (*key.ids, mid, expected)).fetchall()
        invalidation.revoke_proofs(conn, [r[0] for r in dependent])
        invalidation.revoke_proofs(conn, proofs)
        indexing.enqueue(conn, policy, "fact", replacement, expected+1)
        return replacement, expected+1
