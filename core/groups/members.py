"""A Telegram person can have many independent group memberships."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass

from core.events import GroupEvent


@dataclass(frozen=True, slots=True)
class Member:
    """A verified Telegram user, never a sender chat or a forwarded origin."""

    user_id: str
    name: str
    kind: str = "user"
    role: str | None = None
    status: str = "member"


def observe(conn: sqlite3.Connection, chat_id: str, member: Member, *, source: str,
            observed: float | None = None) -> bool:
    """Preserve private names, sentiment, manual pins and newer membership evidence."""
    uid = member.user_id
    if not uid or member.kind not in ("self", "user", "bot"):
        return False
    from core.groups.forgetting import cutoff
    boundary = cutoff(conn, uid)
    if boundary and not boundary["returned"]:
        return False
    observed = time.time() if observed is None else observed
    conn.execute("""
        INSERT INTO users(user_id, user_name, relationship_type, actor_kind)
        VALUES(?,?, 'auto', ?) ON CONFLICT(user_id) DO UPDATE SET
            user_name=coalesce(nullif(users.user_name,''),excluded.user_name),
            actor_kind=excluded.actor_kind
    """, (uid, member.name or None, member.kind))
    row = conn.execute("""
        INSERT INTO chat_members(chat_id, user_id, role, member_kind, member_status, public_name,
                                 observed_via, first_seen, last_seen)
        VALUES(?,?,coalesce(?, 'member'),?,?,?,?,?,?)
        ON CONFLICT(chat_id,user_id) DO UPDATE SET
            role=coalesce(?,chat_members.role), member_kind=excluded.member_kind,
            member_status=excluded.member_status,
            public_name=coalesce(nullif(excluded.public_name,''),chat_members.public_name),
            observed_via=excluded.observed_via, last_seen=excluded.last_seen
        WHERE coalesce(chat_members.last_seen,0)<=excluded.last_seen
    """, (chat_id, uid, member.role, member.kind, member.status, member.name,
          source, observed, observed, member.role))
    return bool(row.rowcount)


def observe_sender(conn: sqlite3.Connection, event: GroupEvent) -> bool:
    """Private chats are never created as a side effect of a group message."""
    from core.groups.forgetting import contact, permitted
    if not permitted(conn, event):
        return False
    if event.candidate and not contact(conn, event.author_id, event.sent):
        return False
    return observe(conn, event.key.chat_id,
                   Member(event.author_id, event.author_name, event.author_kind),
                   source="message", observed=event.received)


def member_row(conn, chat_id: str, user_id: str):
    """Get membership and shared relationship attributes, without private nicknames."""
    return conn.execute("""
        SELECT m.*, u.sentiment, u.relationship_type
        FROM chat_members m JOIN users u USING(user_id)
        WHERE m.chat_id=? AND m.user_id=?
    """, (chat_id, user_id)).fetchone()
