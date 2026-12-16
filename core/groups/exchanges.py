"""Only two-sided, attributable group exchanges can affect personal relationships."""
from __future__ import annotations

from core.events import ConversationKey
from core.groups import audience
from core.groups.policy import policy_for
from core.relationships import MEANINGFUL_CHUNK


def install(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_exchanges (
            incoming TEXT PRIMARY KEY REFERENCES group_message_meta(chunk_id) ON DELETE CASCADE,
            outgoing TEXT NOT NULL REFERENCES group_message_meta(chunk_id) ON DELETE CASCADE,
            peer TEXT NOT NULL, chat_id TEXT NOT NULL, topic_id TEXT NOT NULL,
            contact INTEGER NOT NULL, assessed TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_exchange_peer ON group_exchanges(peer,assessed,contact);
        CREATE INDEX IF NOT EXISTS idx_exchange_sent ON group_exchanges(outgoing);
        CREATE VIEW IF NOT EXISTS current_exchanges AS
            SELECT x.*,a.version AS in_version,b.version AS out_version,
                a.message_id AS question,b.message_id AS answer,
                a.read_seq AS in_seq,b.read_seq AS out_seq,a.sent AS in_time,b.sent AS out_time
            FROM group_exchanges x JOIN group_message_meta a ON a.chunk_id=x.incoming
            JOIN group_message_meta b ON b.chunk_id=x.outgoing JOIN users u ON u.user_id=x.peer
            WHERE u.actor_kind='user' AND u.relationship_type!='blocked' AND b.turn_id IS NOT NULL
            AND NOT (a.automatic OR a.forwarded OR a.quoted OR a.service OR b.service OR b.forwarded)
            AND NOT EXISTS (SELECT 1 FROM group_receipts r WHERE r.chat_id=x.chat_id AND
                ((r.message_id=a.message_id AND (r.deleted OR r.version>a.version)) OR
                 (r.message_id=b.message_id AND (r.deleted OR r.version>b.version))));
    """)


def _track(conn, a, b):
    if (not a or not b or a["author_kind"] != "user" or not b["outgoing"] or not b["turn_id"] or
            a["automatic"] or a["forwarded"] or a["quoted"] or b["author_kind"] != "self" or
            not audience.member(conn, a["chat_id"], a["author_id"])):
        return
    if conn.execute(f"SELECT count(*) FROM chunks WHERE chunk_id IN (?,?) AND {MEANINGFUL_CHUNK}",
                    (a["chunk_id"], b["chunk_id"])).fetchone()[0] != 2:
        return
    conn.execute("INSERT OR IGNORE INTO group_exchanges VALUES(?,?,?,?,?,?,NULL)",
                 (a["chunk_id"], b["chunk_id"], a["author_id"], a["chat_id"], a["topic_id"],
                  max(a["sent"], b["sent"])))


def observe(conn, key, mid):
    """Match both arrival orders. An outgoing from another device has no acknowledged turn."""
    row = conn.execute("SELECT * FROM group_message_meta WHERE chat_id=? AND topic_id=? AND message_id=?",
                       (*key.ids, mid)).fetchone()
    if not row:
        return
    if row["parent_id"]:
        parent = conn.execute("SELECT * FROM group_message_meta WHERE chat_id=? AND topic_id=? AND message_id=?",
                              (*key.ids, row["parent_id"])).fetchone()
        if row["outgoing"]:
            _track(conn, parent, row)
        else:
            _track(conn, row, parent)
    for child in conn.execute("""
        SELECT * FROM group_message_meta WHERE chat_id=? AND topic_id=? AND parent_id=? AND outgoing!=?
    """, (*key.ids, mid, row["outgoing"])):
        if child["outgoing"]:
            _track(conn, row, child)
        else:
            _track(conn, child, row)
    # A plain reply has a clear audience only in a single-speaker direct turn.
    if row["outgoing"] and row["turn_id"] and not row["parent_id"] and row["generation"] is not None:
        previous = conn.execute("""
            SELECT * FROM group_message_meta WHERE chat_id=? AND topic_id=? AND generation=?
            AND sent BETWEEN ? AND ? AND read_seq<? ORDER BY read_seq DESC LIMIT 10
        """, (*key.ids, row["generation"], row["sent"]-120, row["sent"], row["read_seq"])).fetchall()
        turn = []
        for prior in previous:
            if prior["outgoing"]:
                break
            turn.append(prior)
        direct = [r for r in turn if r["direct"]]
        if len(previous) < 10 and len(direct) == 1 and len({r["author_id"] for r in turn}) == 1:
            _track(conn, direct[0], row)


def _episode(conn, row):
    record = conn.execute("""
        SELECT e.id,e.version FROM group_episode_sources s JOIN group_episodes e ON e.id=s.episode_id
        WHERE s.chat_id=? AND s.message_id=? AND s.version=? AND s.covered=1 AND e.status='published'
    """, (row["chat_id"], row["question"], row["in_version"])).fetchone()
    return list(record) if record else None


def _neighbour(conn, row):
    """Include only an explicit third-party parent of the pair, with a separate speaker label."""
    return conn.execute("""
        SELECT other.chunk_id,other.version,substr(c.content,1,160) AS text FROM group_message_meta m
        JOIN group_message_meta other ON other.chat_id=m.chat_id AND other.topic_id=m.topic_id
        AND other.message_id=m.parent_id JOIN chunks c ON c.chunk_id=other.chunk_id
        JOIN users u ON u.user_id=other.author_id
        WHERE m.chunk_id IN (?,?) AND other.author_kind='user' AND other.author_id!=?
        AND other.read_seq<m.read_seq AND other.redacted=0 AND u.relationship_type!='blocked'
        AND NOT (other.quoted OR other.automatic OR other.forwarded OR other.service)
        AND NOT EXISTS (SELECT 1 FROM group_receipts r WHERE r.chat_id=other.chat_id
            AND r.message_id=other.message_id AND (r.deleted OR r.version>other.version))
        ORDER BY other.read_seq DESC LIMIT 1
    """, (row["incoming"], row["outgoing"], row["peer"])).fetchone()


def _identity(conn, row, policy):
    other = _neighbour(conn, row)
    return {"incoming": row["incoming"], "outgoing": row["outgoing"], "in_version": row["in_version"],
            "context": [other["chunk_id"], other["version"]] if other else None,
            "out_version": row["out_version"], "policy": policy.version, "episode": _episode(conn, row)}


def _permitted(conn, row):
    policy = policy_for(ConversationKey(row["chat_id"], row["topic_id"]), conn=conn)
    if policy and policy.active and policy.permits("night") and policy.permits("liquid"):
        return policy
    return None


def collect(conn, peer, *, through, limit=12, include=None):
    """Use local labels to separate groups. Never include a general transcript."""
    messages, refs, policies = [], [], {}
    for row in conn.execute("""
        SELECT * FROM current_exchanges WHERE peer=? AND assessed IS NULL
        AND in_seq<=? AND out_seq<=? ORDER BY contact,in_seq
    """, (peer, through, through)):
        policy = _permitted(conn, row)
        if not policy or include and not include(policy, row):
            continue
        episode = _episode(conn, row)
        if episode and conn.execute("""
            SELECT 1 FROM current_exchanges x JOIN group_episode_sources s
            ON x.chat_id=s.chat_id AND x.question=s.message_id AND x.in_version=s.version
            WHERE x.peer=? AND x.assessed IS NOT NULL AND s.covered=1 AND s.episode_id=?
        """, (peer, episode[0])).fetchone():
            continue
        policies.setdefault(policy.key, policy)
        location = f"group-{list(policies).index(policy.key)+1}"
        pair = []
        for kind, label in (("incoming", "Собеседник"), ("outgoing", "Мила")):
            text = conn.execute("SELECT substr(content,1,600) FROM chunks WHERE chunk_id=?", (row[kind],)).fetchone()
            pair.append({"place": location, "speaker": label, "text": text[0]})
        if int(row["question"]) > int(row["answer"]):
            pair.reverse()
        if other := _neighbour(conn, row):
            messages.append({"place": location, "speaker": "Третье лицо", "context_only": True,
                             "text": other["text"]})
        messages.extend(pair)
        refs.append(_identity(conn, row, policy))
        if len(refs) >= limit:
            break
    return messages, refs, list(policies.values())


def valid(conn, peer, refs):
    for ref in refs:
        row = conn.execute("SELECT * FROM current_exchanges WHERE incoming=? AND peer=? AND assessed IS NULL",
                           (ref["incoming"], peer)).fetchone()
        if not row or not (policy := _permitted(conn, row)):
            return False
        current = _identity(conn, row, policy)
        if ref["episode"] is None:
            current["episode"] = None  # The first publication may occur in this same sleep commit.
        if current != ref:
            return False
    return True


def consume(conn, refs, night):
    conn.executemany("UPDATE group_exchanges SET assessed=? WHERE incoming=? AND assessed IS NULL",
                     ((night, r["incoming"]) for r in refs))
