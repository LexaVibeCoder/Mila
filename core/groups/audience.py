"""One disclosure decision for cards, prompts, tools, search and private continuation."""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Literal

from core.events import ConversationKey
from core.groups.policy import Policy, policy_for
from core.groups.schema import add_columns
from core.groups.tokens import encoded

Kind = Literal["message", "fact", "summary", "plan", "portrait", "hint", "agreement", "session_summary"]
Scope = Literal["topic", "author", "public", "participants", "sensitive"]


def install(conn):
    """Existing memories remain private. Public rights always need live independent proof."""
    add_columns(conn, "memories", private_origin="INTEGER NOT NULL DEFAULT 1",
                revision="INTEGER NOT NULL DEFAULT 1", manually_edited="INTEGER NOT NULL DEFAULT 0",
                fact_status="TEXT NOT NULL DEFAULT 'current'", replaces_id="TEXT")
    add_columns(conn, "group_profiles", audience_version="INTEGER NOT NULL DEFAULT 0")
    add_columns(conn, "group_message_meta", audience_version="INTEGER NOT NULL DEFAULT 0")
    conn.executescript("""
        CREATE VIEW IF NOT EXISTS private_memories AS
            SELECT rowid AS rowid,* FROM memories WHERE private_origin=1 AND fact_status='current';
        CREATE TABLE IF NOT EXISTS group_items (
            id TEXT PRIMARY KEY, kind TEXT NOT NULL, subject TEXT NOT NULL DEFAULT '',
            version INTEGER NOT NULL, body TEXT NOT NULL, created REAL NOT NULL, valid_until REAL,
            status TEXT NOT NULL, replaces TEXT, episode_id TEXT, manual INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_items_subject ON group_items(kind,subject,status);
        CREATE TABLE IF NOT EXISTS memory_evidence (
            proof TEXT NOT NULL, item_kind TEXT NOT NULL, item_id TEXT NOT NULL, item_version INTEGER NOT NULL,
            chat_id TEXT NOT NULL, topic_id TEXT NOT NULL, message_id TEXT NOT NULL, source_version INTEGER NOT NULL,
            audience_version INTEGER NOT NULL, author_id TEXT NOT NULL, scope TEXT NOT NULL,
            participants TEXT NOT NULL, valid_until REAL, retained INTEGER NOT NULL DEFAULT 0,
            revoked INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(proof,chat_id,message_id)
        );
        CREATE INDEX IF NOT EXISTS idx_proof_source ON memory_evidence(chat_id,topic_id,message_id);
        CREATE INDEX IF NOT EXISTS idx_proof_item ON memory_evidence(item_kind,item_id,item_version);
        CREATE INDEX IF NOT EXISTS idx_proof_expiry ON memory_evidence(valid_until);
        CREATE TABLE IF NOT EXISTS group_access_epoch (
            id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL DEFAULT 0
        );
        INSERT OR IGNORE INTO group_access_epoch VALUES(1,0);
    """)
    conn.executescript("""
        CREATE TRIGGER IF NOT EXISTS new_member_audience AFTER INSERT ON chat_members
        WHEN NEW.observed_via='update' AND NEW.member_status='member'
        BEGIN UPDATE group_profiles SET audience_version=audience_version+1 WHERE chat_id=NEW.chat_id; END;
        CREATE TRIGGER IF NOT EXISTS returning_member_audience AFTER UPDATE OF member_status ON chat_members
        WHEN OLD.member_status!='member' AND NEW.member_status='member'
        BEGIN UPDATE group_profiles SET audience_version=audience_version+1 WHERE chat_id=NEW.chat_id; END;
        CREATE TRIGGER IF NOT EXISTS group_audience_changed AFTER UPDATE OF audience_version ON group_profiles
        BEGIN UPDATE group_access_epoch SET revision=revision+1; END;
        CREATE TRIGGER IF NOT EXISTS changed_memory_body AFTER UPDATE OF content ON memories
        WHEN NEW.content!=OLD.content AND NEW.revision=OLD.revision
        BEGIN
            UPDATE memories SET revision=revision+1,manually_edited=1,faiss_id=NULL WHERE mem_id=NEW.mem_id;
            UPDATE group_access_epoch SET revision=revision+1;
        END;
    """)
    for table in ("memory_evidence", "group_items", "group_access", "group_message_meta"):
        for op in ("INSERT", "UPDATE", "DELETE"):
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS epoch_{table}_{op} AFTER {op} ON {table}
                BEGIN UPDATE group_access_epoch SET revision=revision+1; END
            """)


@dataclass(frozen=True, slots=True)
class Audience:
    """The application, never model arguments, constructs the current destination."""
    policy: Policy | None = None
    peer: str = ""

    def __post_init__(self):
        if bool(self.peer) == bool(self.policy):
            raise ValueError("Choose exactly one audience")

    def current(self, conn):
        if self.policy:
            return self.policy.active and self.policy.current(conn=conn)
        return bool(self.peer and conn.execute(
            "SELECT 1 FROM users WHERE user_id=? AND actor_kind='user' AND relationship_type!='blocked'",
            (self.peer,)).fetchone())

    def cache_key(self, conn):
        revision = conn.execute("SELECT revision FROM group_access_epoch WHERE id=1").fetchone()[0]
        if self.policy:
            return (*self.policy.key.ids, self.policy.version, revision)
        return ("private", self.peer, revision)


def member(conn, chat_id: str, user_id: str) -> bool:
    """A known person in a different chat is not automatically a member here."""
    return bool(conn.execute("""
        SELECT 1 FROM chat_members m JOIN users u USING(user_id)
        WHERE m.chat_id=? AND m.user_id=? AND m.member_status='member' AND m.member_kind='user'
        AND u.actor_kind='user' AND u.relationship_type!='blocked'
    """, (chat_id, user_id)).fetchone())


def source(conn, key, message_id, version):
    """Return a still-current displayed original, never a newer unseen edit."""
    return conn.execute("""
        SELECT m.*, c.content,c.kind FROM group_message_meta m JOIN chunks c USING(chunk_id)
        WHERE m.chat_id=? AND m.topic_id=? AND m.message_id=? AND m.version=? AND m.redacted=0
        AND NOT EXISTS (SELECT 1 FROM group_receipts r WHERE r.chat_id=m.chat_id
            AND r.message_id=m.message_id AND (r.deleted OR r.version>m.version))
    """, (*key.ids, message_id, version)).fetchone()


def prove(conn, kind: Kind, item_id: str, revision: int, key: ConversationKey,
          refs, *, scope: Scope, valid_until=None, participants=()) -> str:
    """Within a proof every source is required. Different proofs are independent."""
    if scope not in ("topic", "author", "public", "participants", "sensitive"):
        raise ValueError("Unknown scope")
    refs = sorted(set(refs))
    if not refs:
        raise ValueError("Missing evidence")
    sources = [source(conn, key, *ref) for ref in refs]
    if not all(sources):
        raise ValueError("Missing or stale source")
    recipients = encoded(sorted(set(participants)))
    proof = hashlib.sha256(encoded([kind, item_id, revision, key.ids, refs, scope, recipients]).encode()).hexdigest()
    conn.executemany("""
        INSERT OR IGNORE INTO memory_evidence(proof,item_kind,item_id,item_version,chat_id,topic_id,
            message_id,source_version,audience_version,author_id,scope,participants,valid_until)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, ((proof, kind, item_id, revision, *key.ids, r["message_id"], r["version"],
           r["audience_version"], r["author_id"], scope, recipients, valid_until) for r in sources))
    return proof


def _allows(conn, target, row, subject, now):
    if row["revoked"] or row["scope"] == "sensitive" or (
            row["valid_until"] is not None and row["valid_until"] <= now):
        return False
    key = ConversationKey(row["chat_id"], row["topic_id"])
    origin = policy_for(key, conn=conn, now=now)
    if not origin or not origin.active:
        return False
    if not row["retained"] and not source(conn, key, row["message_id"], row["source_version"]):
        return False
    if target.policy:
        if subject and not member(conn, target.policy.key.chat_id, subject):
            return False
        if key != target.policy.key:
            return row["scope"] == "public"
        version = conn.execute("SELECT audience_version FROM group_profiles WHERE chat_id=?",
                               (key.chat_id,)).fetchone()
        return bool(version and (version[0] == row["audience_version"] or row["scope"] == "public"))
    if row["scope"] == "participants":
        return (target.peer in json.loads(row["participants"]) and row["item_kind"] == "plan"
                and member(conn, key.chat_id, target.peer))
    return (row["scope"] in ("author", "public") and
            row["author_id"] == subject == target.peer)


def allowed(conn, target: Audience, kind: Kind, item_id: str, *, now=None, evidence=None) -> bool:
    """Never union fragments of two partial or expired proofs into one permission."""
    now = time.time() if now is None else now
    if not target.current(conn):
        return False
    if kind == "message":
        if not target.policy:
            return False
        key = target.policy.key
        r = conn.execute("""
            SELECT m.message_id,m.version FROM group_message_meta m JOIN group_profiles p USING(chat_id)
            WHERE m.chunk_id=? AND m.chat_id=? AND m.topic_id=? AND m.audience_version=p.audience_version
            AND NOT EXISTS (SELECT 1 FROM users WHERE user_id=m.author_id AND relationship_type='blocked')
        """, (item_id, *key.ids)).fetchone()
        return bool(r and source(conn, key, *r))
    if kind == "fact":
        row = conn.execute("SELECT * FROM memories WHERE mem_id=?", (item_id,)).fetchone()
        if not row or row["fact_status"] != "current":
            return False
        subject, version = row["user_id"], row["revision"]
        if row["private_origin"] and target.peer == subject:
            return True
    else:
        row = conn.execute("SELECT * FROM group_items WHERE id=? AND kind=?", (item_id, kind)).fetchone()
        if not row or row["status"] not in ("current", "open") or (
                row["valid_until"] is not None and row["valid_until"] <= now):
            return False
        subject, version = row["subject"], row["version"]
        if kind == "portrait":
            for mid, revision in conn.execute(
                    "SELECT mem_id,revision FROM group_portrait_inputs WHERE item_id=?", (item_id,)):
                if (not conn.execute("SELECT 1 FROM memories WHERE mem_id=? AND revision=? AND user_id=?",
                                     (mid, revision, subject)).fetchone()
                        or not allowed(conn, target, "fact", mid, now=now)):
                    return False
    proofs = {}
    for item in conn.execute("""
        SELECT * FROM memory_evidence WHERE item_kind=? AND item_id=? AND item_version=?
    """, (kind, item_id, version)):
        proofs.setdefault(item["proof"], []).append(item)
    permitted = False
    for items in proofs.values():
        if all(_allows(conn, target, r, subject, now) for r in items):
            if evidence is None:
                return True
            permitted = True
            evidence.extend(items)
    return permitted


def visible(conn, target: Audience, kind: Kind, subject: str = "", *, limit=6, now=None) -> list:
    """Expose just an identifier and the permitted statement, never private origin metadata."""
    if kind == "fact":
        rows = conn.execute("""
            SELECT mem_id,content FROM memories WHERE user_id=? AND fact_status='current'
              AND (type='fact' OR type IS NULL) ORDER BY manually_edited DESC,time DESC
        """, (subject,))
    else:
        rows = conn.execute("""
            SELECT id,body FROM group_items WHERE kind=? AND subject=?
            AND status IN ('current','open') ORDER BY manual DESC,created DESC
        """, (kind, subject))
    result = []
    for item_id, body in rows:
        if len(result) >= limit:
            break
        if allowed(conn, target, kind, item_id, now=now):
            result.append({"id": item_id, "body": body})
    return result


def permits_original(conn, policy, event) -> bool:
    """Constrain original text and media to the exact topic and the current roster."""
    from core.groups import inbox
    if event.key != policy.key or policy.muted or not inbox.current(conn, event):
        return False
    if policy.mode == "shadow":
        # This connection is the isolated, version-bound shadow buffer.
        from core.groups.attention import blocked
        return not blocked(event.author_id)
    row = conn.execute("""
        SELECT audience_version FROM group_profiles WHERE chat_id=? AND NOT EXISTS (
            SELECT 1 FROM users WHERE user_id=? AND relationship_type='blocked')
    """, (event.key.chat_id, event.author_id)).fetchone()
    return bool(row and row[0] == event.audience_version)


def card(conn, target: Audience, subject: str, *, grants=None):
    """Render the public portion of a member's card without disclosing any private nicknames."""
    from core.relationships import incoming_count, relationship_tier
    from core.groups.tokens import shorten

    if (not target.current(conn) or not target.policy or
            not member(conn, target.policy.key.chat_id, subject)):
        return {}
    row = conn.execute("SELECT sentiment,relationship_type FROM users WHERE user_id=?", (subject,)).fetchone()
    n = incoming_count(conn, subject)
    tier = relationship_tier(row[0] or 0, row[1], n)
    result = {"tone": tier.key if n or row[0] or row[1] not in ("auto", None) else "unknown"}
    details = []
    for kind in ("plan", "portrait", "fact", "hint"):
        for item in visible(conn, target, kind, subject, limit=3):
            if item["body"] not in details and len(details) < 4:
                details.append(shorten(item["body"], 150))
                if grants is not None:
                    grants.append((kind, item["id"]))
    if details:
        result["details"] = details
    return result


def private_continuation(conn, subject: str):
    """Only self-disclosures, never a transcript or another participant's statement."""
    target = Audience(peer=subject)
    result = ["Моё обещание: " + r["body"][:180] for r in visible(conn, target, "plan", limit=2)]
    for row in conn.execute("""
        SELECT DISTINCT m.mem_id,m.content FROM memories m JOIN memory_evidence e ON m.mem_id=e.item_id
        WHERE m.user_id=? AND m.private_origin=0 AND m.fact_status='current' AND e.scope IN ('author','public')
        ORDER BY m.time DESC
    """, (subject,)):
        if allowed(conn, target, "fact", row[0]):
            result.append(row[1][:220])
            if len(result) == 4:
                break
    return result
