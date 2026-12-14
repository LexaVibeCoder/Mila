"""One account-wide focus. Compare and transition in the same short SQLite write."""
from __future__ import annotations

import time
from contextlib import closing, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone

from core import db, presence
from core.events import ConversationKey
from core.groups import inbox, notices
from core.groups.policy import Policy, policy_for


def install(conn):
    """Persist boundaries independently of Telegram read status."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_visits (
            generation INTEGER PRIMARY KEY, chat_id TEXT NOT NULL, topic_id TEXT NOT NULL,
            policy_version TEXT NOT NULL, started REAL NOT NULL, renew_at REAL NOT NULL,
            anchor_id TEXT NOT NULL, entry_seq INTEGER NOT NULL, seen_seq INTEGER NOT NULL DEFAULT 0,
            ended REAL, exit_reason TEXT, fetched INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_visits_key ON group_visits(chat_id, topic_id, started);
    """)
    from core.groups.schema import add_columns
    add_columns(conn, "group_visits", fetched="INTEGER NOT NULL DEFAULT 0")
    presence._ensure_table(conn)


@dataclass(frozen=True, slots=True)
class Visit:
    policy: Policy
    generation: int
    started: float
    renew_at: float
    anchor_id: str
    entry_seq: int
    seen_seq: int
    last_contact: float | None

    @property
    def key(self):
        return self.policy.key

    @property
    def snapshot(self):
        return (*self.key.ids, self.generation)

    @property
    def owner(self):
        return f"visit-{self.generation}"

    def current(self, conn=None):
        visit = active(conn)
        return bool(visit and self.snapshot == visit.snapshot and self.policy == visit.policy)


def active(conn=None) -> Visit | None:
    """No implicit topic selection or revival of an older generation."""
    with closing(db.get_conn()) if conn is None else nullcontext(conn) as current:
        row = current.execute("""
            SELECT v.*,p.last_contact FROM presence_state p JOIN group_visits v USING(generation)
            WHERE p.id=1 AND p.state='dialog' AND p.focus_chat_id=v.chat_id
                AND p.focus_topic_id=v.topic_id AND v.ended IS NULL
        """).fetchone()
        if row:
            policy = policy_for(ConversationKey(row["chat_id"], row["topic_id"]), conn=current)
            if policy and policy.active and policy.version == row["policy_version"]:
                return Visit(policy, row["generation"], row["started"], row["renew_at"], row["anchor_id"],
                             row["entry_seq"], row["seen_seq"], row["last_contact"])
    return None


def close_visit(conn, generation, reason: str) -> None:
    """Revoke this visit's holds without consuming unprocessed messages."""
    conn.execute("UPDATE group_visits SET ended=?, exit_reason=? WHERE generation=? AND ended IS NULL",
                 (time.time(), reason, generation))
    inbox.release(conn, f"visit-{generation}")


def enter(controller, notice) -> Visit | None:
    """Pin all current invitations up to N. Later arrivals are a separate batch."""
    policy = notice.primary.policy
    key = policy.key
    if not policy.active or not notice.valid(controller):
        return None
    now = time.time()
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM presence_state WHERE id=1").fetchone()
        current = (row["focus_chat_id"], row["focus_topic_id"], row["generation"])
        if (current != notice.focus or current[:2] == key.ids or row["state"] == "sleep" or
                not policy.current(conn=conn) or not notice.valid(controller)):
            return None
        actual = conn.execute("""
            SELECT count(*) FROM group_notices WHERE shown=? AND chat_id=? AND topic_id=?
            AND granted=0 AND expires>? AND policy_version=?
        """, (notice.token, *key.ids, now, policy.version)).fetchone()[0]
        if actual != len(notice.signals):
            return None
        generation = current[2] + 1
        through = inbox.boundary(conn, key)
        if current[1] is not None:
            close_visit(conn, current[2], "switched")
        conn.execute("""
            UPDATE presence_state SET state='dialog', focus_chat_id=?, focus_topic_id=?,
                generation=?, updated_at=?, focus_user_name=NULL, note='', last_contact=NULL WHERE id=1
        """, (*key.ids, generation, datetime.now(timezone.utc).isoformat()))
        conn.execute("""
            INSERT INTO group_visits(generation, chat_id, topic_id, policy_version, started, renew_at,
                                     anchor_id, entry_seq) VALUES(?,?,?,?,?,?,?,?)
        """, (generation, *key.ids, policy.version, now, now+900, notice.primary.event.message_id, through))
        events = [s.event for s in notice.signals]
        for mid, seq in conn.execute("""
            SELECT message_id,seq FROM group_notices WHERE chat_id=? AND topic_id=? AND seq<=?
              AND policy_version=? AND reason IN ('mention','reply_to_self') AND expires>?
        """, (*key.ids, through, policy.version, now)).fetchall():
            event = inbox.message(conn, key, mid)
            if event and event.seq == seq:
                events.append(event)
        inbox.hold(conn, events, f"visit-{generation}", now+900, priority=3)
        notices.purge(conn, key.chat_id, key=key, through=through)
        visit = active(conn)
        if not visit:
            conn.rollback()
            return None
    presence.changed()
    return visit


def leave(generation: int, reason: str) -> bool:
    """Exit only this group visit, never a later private or group dialog."""
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        won = conn.execute("""
            UPDATE presence_state SET state='rest', focus_chat_id=NULL, focus_topic_id=NULL,
                focus_user_name=NULL, note='', last_contact=NULL, generation=generation+1, updated_at=?
            WHERE id=1 AND state='dialog' AND focus_topic_id IS NOT NULL AND generation=?
        """, (datetime.now(timezone.utc).isoformat(), generation)).rowcount
        if not won:
            return False
        close_visit(conn, generation, reason)
    presence.changed()
    return True
