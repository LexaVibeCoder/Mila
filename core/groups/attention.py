"""Route explicit Telegram invitations without consulting a decision model."""

from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import dataclass, replace

from pytdbot import types as td

from core import db
from core.events import GroupEvent, GroupRoute
from core.groups import audience, inbox
from core.groups.normalize import provisional_key
from core.groups.policy import Policy


def awake() -> bool:
    """Read the sleep fence without creating state in a shadow-only process."""
    with closing(db.get_conn()) as conn:
        for table in ("sleep_state", "presence_state"):
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                row = conn.execute(f"SELECT state FROM {table} WHERE id=1").fetchone()
                if row and (row[0] != "awake" if table == "sleep_state" else row[0] == "sleep"):
                    return False
    return True


def mentions_account(event: GroupEvent, me) -> bool:
    """Only TDLib entities outside quoted and forwarded content can give priority."""
    if event.forwarded or not getattr(me, "id", None):
        return False
    usernames = getattr(me, "usernames", None)
    active = getattr(usernames, "active_usernames", None)
    if active is None:
        active = [getattr(usernames, "editable_username", "")]
    allowed = {name.casefold() for name in active if name}
    return str(me.id) in event.mentions or bool(allowed.intersection(event.usernames))


def blocked(user_id: str) -> bool:
    """Explicit communication restrictions take precedence over model choices."""
    with closing(db.get_conn()) as conn:
        return bool(conn.execute(
            "SELECT 1 FROM users WHERE user_id=? AND relationship_type='blocked'", (user_id,),
        ).fetchone())


@dataclass(frozen=True, slots=True)
class Signal:
    """A versioned source and an observable reason, with no model text."""

    policy: Policy
    route: GroupRoute
    event: GroupEvent
    reason: str

    @property
    def direct(self) -> bool:
        return self.reason in ("mention", "reply_to_self")

    def valid(self, controller) -> bool:
        """Recheck the event, parent and current account name before showing a notice."""
        if (controller.stopped or self.policy.muted or not self.policy.current() or
                not awake() or blocked(self.event.author_id)):
            return False
        with controller.stores.open(self.policy) as conn:
            if not audience.permits_original(conn, self.policy, self.event):
                return False
            if self.reason == "quiet_initiative":
                from core.groups import initiative
                return initiative.current(conn, self.policy, self.event)
            if self.reason == "reply_to_self":
                return (self.event.parent_author == str(controller.bot.me.id) and
                        not inbox.deleted(conn, self.event.key, self.event.parent_id))
            if self.reason == "mention":
                return mentions_account(self.event, controller.bot.me)
            return True


async def classify(controller, policy: Policy, route: GroupRoute, event: GroupEvent) -> Signal | None:
    """Resolve at most one parent, never crossing a topic or reviving a deletion."""
    signal = Signal(policy, route, event, "background")
    if not event.candidate or route.key != event.key or policy.key != event.key or not signal.valid(controller):
        return None
    me = controller.bot.me
    if mentions_account(event, me):
        return replace(signal, reason="mention")
    if not event.parent_id or event.forwarded:
        return signal
    # The incoming event that enrolled a group is the lower bound. Its reply
    # reference does not authorize fetching a pre-enrollment message or author.
    if policy.first_message and (not event.parent_id.isdecimal() or
                                 int(event.parent_id) < policy.first_message):
        return signal
    with controller.stores.open(policy) as conn:
        if inbox.deleted(conn, event.key, event.parent_id):
            return signal
        parent = inbox.message(conn, event.key, event.parent_id)
        if parent:
            author = parent.author_id if parent.author_kind in ("user", "self", "bot") else ""
        else:
            author = event.parent_author
        known_elsewhere = conn.execute("""
            SELECT 1 FROM group_inbox WHERE chat_id=? AND message_id=? AND topic_id!=?
        """, (event.key.chat_id, event.parent_id, event.key.topic_id)).fetchone()
    if not parent and not author and not known_elsewhere:
        try:
            async with asyncio.timeout(2):
                result = await controller.bot.app.getMessage(
                    chat_id=int(event.key.chat_id), message_id=int(event.parent_id))
            if (isinstance(result, td.Message) and provisional_key(result) == event.key
                    and str(result.id) == event.parent_id and isinstance(result.sender_id, td.MessageSenderUser)
                    and not result.sending_state and not result.scheduling_state):
                author = str(result.sender_id.user_id)
        except Exception:
            pass  # An unavailable parent confers no priority.
    if not signal.valid(controller):
        return None
    if author:
        event = replace(event, parent_author=author)
        with controller.stores.open(policy, write=True) as conn:
            if inbox.deleted(conn, event.key, event.parent_id):
                return signal
            if not inbox.enrich(conn, event):
                return None
        signal = replace(signal, event=event)
    return replace(signal, reason="reply_to_self") if author == str(me.id) else signal
