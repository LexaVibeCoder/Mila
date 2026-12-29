"""One account-wide focus. Compare and transition in the same short SQLite write."""
from __future__ import annotations

import asyncio
import logging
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
    add_columns(conn, "group_visits", fetched="INTEGER NOT NULL DEFAULT 0", exit_seq="INTEGER",
                routed="INTEGER NOT NULL DEFAULT 0", initial_done="INTEGER NOT NULL DEFAULT 0")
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
    initial_done: bool = False

    @property
    def initial(self):
        # Older visits already had a positive seen frontier after the initial
        # turn. An empty topic requires a distinct durable completion marker.
        return not self.seen_seq and not self.initial_done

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
                             row["entry_seq"], row["seen_seq"], row["last_contact"], bool(row["initial_done"]))
    return None


def close_visit(conn, generation, reason: str) -> None:
    """Revoke this visit's holds without consuming unprocessed messages."""
    conn.execute("""
        UPDATE group_visits SET ended=?,exit_reason=?,exit_seq=(
            SELECT max(seq) FROM group_inbox WHERE chat_id=group_visits.chat_id AND topic_id=group_visits.topic_id
        ) WHERE generation=? AND ended IS NULL
    """, (time.time(), reason, generation))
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
        # A quiet opportunity is an autonomous visit, not a new invitation
        # received half an hour ago. Its old lines remain historical context.
        anchor = "" if notice.primary.reason == "quiet_initiative" else notice.primary.event.message_id
        conn.execute("""
            INSERT INTO group_visits(generation, chat_id, topic_id, policy_version, started, renew_at,
                                     anchor_id, entry_seq) VALUES(?,?,?,?,?,?,?,?)
        """, (generation, *key.ids, policy.version, now, now+900, anchor, through))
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


def enter_selected(controller, choice, route, expected, *, from_private=False):
    """Atomically open a chosen group from rest or its exact private focus snapshot."""
    from core.groups import attention, audience, selection
    from core.groups.policy import known_group_topics
    from core.tools.executor import group_speech_allowed

    policy, key, now = choice.policy, choice.policy.key, time.time()
    if controller.stopped or not attention.awake() or not group_speech_allowed():
        return None
    if (not route or not route.can_send or route.key != key or route.kind != choice.kind
            or route.telegram_group_id != choice.telegram_group_id):
        return None
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT state,focus_chat_id,focus_topic_id,generation FROM presence_state WHERE id=1").fetchone()
        if not row or tuple(row)[1:] != expected:
            return None
        private_switch = bool(from_private and row[0] == 'dialog' and row[1] and row[2] is None
                              and conn.execute("SELECT 1 FROM chats WHERE chat_id=? AND chat_kind='private'",
                                               (row[1],)).fetchone())
        resting = row[0] == 'rest' and expected[:2] == (None,None) and not from_private
        if not (resting or private_switch):
            return None
        if (not policy.current(conn=conn) or not selection.allowed(conn, policy)
                or not selection.entry_available(conn, policy) or inbox.boundary(conn, key) != choice.through):
            return None
        if not any((r['chat_id'],r['topic_id'],r['alias'],r['chat_kind'],r['telegram_group_id']) ==
                   (*key.ids,choice.alias,choice.kind,choice.telegram_group_id) for r in known_group_topics(conn)):
            return None
        # Only previously admitted, audience-current originals; do not hydrate history here.
        rows = [e for e in inbox.timeline(conn,key,through=choice.through,limit=25)
                if audience.permits_original(conn,policy,e) and int(e.message_id)>=policy.first_message]
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='sleep_state'").fetchone():
            sleep = conn.execute("SELECT state FROM sleep_state WHERE id=1").fetchone()
            if sleep and sleep[0] != 'awake':
                return None
        generation = expected[2]+1
        conn.execute("""
            UPDATE presence_state SET state='dialog',focus_chat_id=?,focus_topic_id=?,generation=?,
                updated_at=?,focus_user_name=NULL,note='',last_contact=NULL WHERE id=1
        """,(*key.ids,generation,datetime.now(timezone.utc).isoformat()))
        conn.execute("""
            INSERT INTO group_visits(generation,chat_id,topic_id,policy_version,started,renew_at,anchor_id,entry_seq)
            VALUES(?,?,?,?,?,?,?,?)
        """,(generation,*key.ids,policy.version,now,now+900,'',choice.through))
        inbox.hold(conn, rows, f'visit-{generation}', now+900, priority=3)
        # Do not duplicate the separate quiet initiative for the same unchanged opportunity.
        conn.execute("UPDATE group_quiet_opportunities SET claimed=1 WHERE chat_id=? AND topic_id=? AND seq<=?",
                     (*key.ids,choice.through))
        visit=active(conn)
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


def idle_deadline(visit: Visit) -> float:
    """Only substantive contact extends the initial ninety-second reading period."""
    from config import settings
    return (visit.last_contact + getattr(settings, "DIALOG_IDLE_TIMEOUT_SECONDS", 300)
            if visit.last_contact else visit.started + 90)


def contact(conn, generation: int, now: float):
    """Late delivery receipts cannot extend an unrelated or already closed visit."""
    return conn.execute("""
        UPDATE presence_state SET last_contact=max(coalesce(last_contact,0),?)
        WHERE generation=? AND state='dialog' AND focus_topic_id IS NOT NULL
    """, (now, generation)).rowcount


def renew(visit: Visit, now: float):
    """Require a fresh explicit decision at every fifteen-minute boundary."""
    with closing(db.get_conn()) as conn, conn:
        return bool(conn.execute("""
            UPDATE group_visits SET renew_at=? WHERE generation=? AND ended IS NULL AND renew_at<=?
        """, (now+900, visit.generation, now)).rowcount)


def revoke(conn, chat_id: str, reason: str, *, journal_versions: tuple[str, str] | None = None,
           readable_topics: tuple[str, ...] | None = None) -> None:
    """Cancel live capabilities in the same transaction as the policy change."""
    from core.groups import audit
    audit.finish_waiting(conn, chat_id)
    notices.purge(conn, chat_id)
    for table in ("group_cooldowns", "group_missed", "group_bookmarks", "group_holds",
                  "group_queue_depth"):
        conn.execute(f"DELETE FROM {table} WHERE chat_id=?", (chat_id,))
    if journal_versions is None:
        conn.execute("DELETE FROM group_turn_details WHERE chat_id=?", (chat_id,))
    else:
        # A purely operational edit rotates live grants, not the audience of old
        # details. Carry forward only a still-current read grant, never a stale one.
        import json
        old, new = journal_versions
        scope = json.dumps(readable_topics) if readable_topics is not None else None
        conn.execute("""
            UPDATE group_turn_details AS detail SET read_version=?
            WHERE chat_id=? AND coalesce(read_version,(SELECT policy_version FROM group_log
                  WHERE id=detail.log_id))=?
              AND (? IS NULL OR topic_id IN (SELECT value FROM json_each(?)))
        """, (new, chat_id, old, scope, scope))
    conn.execute("UPDATE group_visits SET routed=1 WHERE chat_id=?", (chat_id,))
    row = conn.execute("SELECT generation FROM presence_state WHERE id=1 AND focus_chat_id=? "
                       "AND focus_topic_id IS NOT NULL", (chat_id,)).fetchone()
    if row:
        close_visit(conn, row[0], reason)
        conn.execute("""
            UPDATE presence_state SET state='rest', focus_chat_id=NULL, focus_topic_id=NULL,
                focus_user_name=NULL, note='', last_contact=NULL, generation=generation+1, updated_at=?
            WHERE id=1
        """, (datetime.now(timezone.utc).isoformat(),))


async def route_tail(controller):
    """Reclassify only fresh unconsumed arrivals, once, in the mode after a visit."""
    from core.groups import roster
    from core.groups.attention import awake

    with closing(db.get_conn()) as conn:
        row = conn.execute("""
            SELECT * FROM group_visits WHERE ended IS NOT NULL AND routed=0 ORDER BY ended LIMIT 1
        """).fetchone()
    if not row:
        return
    key = ConversationKey(row["chat_id"], row["topic_id"])
    policy = policy_for(key)
    events = []
    if (policy and policy.active and policy.version == row["policy_version"] and awake()
            and row["exit_reason"] not in ("sleep", "restart", "muted", "access_denied")):
        with closing(db.get_conn()) as conn:
            events = inbox.timeline(conn, key, after=max(row["entry_seq"], row["seen_seq"]),
                                    through=row["exit_seq"])
        events = [e for e in events if e.candidate and time.time()-e.received < notices.DIRECT_TTL]
    with closing(db.get_conn()) as conn, conn:
        if not conn.execute("UPDATE group_visits SET routed=1 WHERE generation=? AND routed=0",
                            (row["generation"],)).rowcount:
            return
    if events and policy.current():
        route = await roster.resolve_route(controller.bot.app, key)
        if route:
            for event in events:
                if controller.stopped or not policy.current():
                    break
                await controller.on_candidate(policy, route, event)


async def monitor(controller):
    """Enforce deadlines during slow calls and notice cross-process policy changes."""
    from core.groups.attention import awake
    from core.groups.queue import focus_snapshot
    while not controller.stopped:
        try:
            controller.reconcile()
            chat, topic, generation = focus_snapshot()
            if topic is not None:
                visit = active()
                reason = None
                if not awake():
                    reason = "sleep"
                elif not visit:
                    reason = "policy_changed"
                elif time.time() >= idle_deadline(visit):
                    reason = "idle" if visit.last_contact else "silent_timeout"
                if reason and leave(generation, reason):
                    controller.focus_changed.set()
            await route_tail(controller)
        except Exception as exc:
            logging.getLogger(__name__).error("Visit check deferred (%s)", type(exc).__name__)
        await asyncio.sleep(2)
