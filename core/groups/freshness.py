"""Detect only updates which can change the meaning or audience of a draft."""
from __future__ import annotations

import time

from pytdbot import types as td

from core.groups import attention, inbox
from core.groups.normalize import provisional_key
from core.tg_adapter import is_cancel_action, is_typing_like_action


def target(plan, me):
    """Native parent, otherwise the most recent explicit caller or participant."""
    if plan.parent:
        return plan.parent
    if plan.notice:
        return plan.notice.primary.event
    candidates = sorted((e for e in plan.seen if e.candidate), key=lambda x: -x.seq)
    return next((e for e in candidates if attention.mentions_account(e, me)
                 or e.parent_author == str(me.id)), candidates[0] if candidates else None)


def conflict(conn, plan, me):
    """A missing target is terminal. A correction can request one fresh decision."""
    recipient = target(plan, me)
    if not recipient:
        # A self-selected initial visit may speak to the group as a whole even
        # if no participant has posted a readable message. Never invent a
        # caller or use this as a fallback for a notice/native reply. The
        # ordinary policy/route/initiative/budget checks still run in delivery.
        entry = conn.execute("""
            SELECT 1 FROM group_visits WHERE generation=? AND chat_id=? AND topic_id=?
            AND anchor_id='' AND entry_seq=? AND seen_seq=? AND initial_done=1 AND ended IS NULL
        """, (plan.focus[2], *plan.key.ids, plan.through, plan.through)).fetchone()
        if plan.notice or plan.parent or plan.via != 'dialog' or not entry:
            return 'cancelled'
        for event in inbox.timeline(conn, plan.key, after=plan.through):
            if event.outgoing and event.author_kind == 'self':
                if not _own_confirmed(conn, plan, event):
                    return 'cancelled'
            elif event.author_kind in ('unknown', 'user') and not event.automatic and not event.service:
                return 'rebuild'
        return None
    if attention.blocked(recipient.author_id):
        return "cancelled"
    by_id = {e.message_id: e for e in plan.seen}
    thread = {recipient.message_id}
    for _ in range(4):
        thread |= {by_id[mid].parent_id for mid in thread if mid in by_id and by_id[mid].parent_id}
    for mid in thread.intersection(by_id):
        if not inbox.current(conn, by_id[mid]):
            return "rebuild" if inbox.message(conn, plan.key, mid) else "cancelled"
    through = plan.through or max(e.seq for e in plan.seen)
    for event in inbox.timeline(conn, plan.key, after=through):
        if plan.notice and event in plan.notice.clarifications:
            continue
        if event.outgoing and event.author_kind == "self":
            # Never answer over a manual outgoing from another Telegram session.
            if not _own_confirmed(conn, plan, event):
                return "cancelled"
        if event.author_kind not in ("unknown", "user") or event.automatic or event.service:
            continue
        if (event.author_id == recipient.author_id or event.parent_id in thread or
                event.message_id in thread or attention.mentions_account(event, me) or
                not event.forwarded and event.parent_author == str(me.id)):
            return "rebuild"
    return None


def _own_confirmed(conn, plan, event):
    ids = (plan.turn_id, *plan.prior_turn_ids)
    marks = ','.join('?' for _ in ids)
    return conn.execute(f"""
        SELECT 1 FROM group_sends WHERE turn_id IN ({marks}) AND confirmed_id=?
        AND chat_id=? AND topic_id=? AND status='confirmed' AND generation IS ?
    """, (*ids, event.message_id, *plan.key.ids, None if plan.notice else plan.focus[2])).fetchone()


class Typing:
    """Short-lived hints indexed by the exact topic and user, never a global timer."""
    def __init__(self):
        self.until = {}

    def update(self, update):
        if not isinstance(update.sender_id, td.MessageSenderUser) or not (key := provisional_key(update)):
            return
        now = time.monotonic()
        identity = key, str(update.sender_id.user_id)
        if is_cancel_action(update.action):
            self.until.pop(identity, None)
        elif is_typing_like_action(update.action):
            if len(self.until) >= 128:
                self.until = {k: v for k, v in self.until.items() if v > now}
            if len(self.until) < 128:
                self.until[identity] = now + 4

    def waiting(self, plan, me):
        actor = target(plan, me)
        return bool(actor and self.until.get((plan.key, actor.author_id), 0) > time.monotonic())
