"""Resumable, conservative enumeration of members visible to the Telegram account."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import closing
from types import SimpleNamespace

from pytdbot import types as td

from core import db
from core.chat_deletion import disable_group
from core.events import ConversationKey, GroupRoute
from core.groups.members import Member, observe
from core.groups.policy import Policy, group_defaults, policy_for, read_options
from core.groups.schema import bind_route
from core.tg_adapter import get_chat, group_route

log = logging.getLogger(__name__)
PAGE_SIZE = 25
MAX_VISIBLE = 10000
REVISIT = 6 * 3600


def configured_chats() -> list[ConversationKey]:
    """Use one allowed route per chat for membership, which spans all its topics."""
    if group_defaults()[0].mode != "active":
        return []
    with closing(db.get_conn()) as conn:
        return [ConversationKey(row["chat_id"], options.topics[0]) for row in conn.execute(
            "SELECT * FROM group_access WHERE mode='active' ORDER BY chat_id"
        ) if (options := read_options(row)).topics]


def _role(status) -> tuple[str | None, str] | None:
    if isinstance(status, td.ChatMemberStatusLeft):
        return None, "left"
    if isinstance(status, td.ChatMemberStatusBanned):
        return None, "banned"
    if isinstance(status, td.ChatMemberStatusCreator):
        return "owner", "member" if status.is_member else "left"
    if isinstance(status, td.ChatMemberStatusAdministrator):
        return "admin", "member"
    if isinstance(status, td.ChatMemberStatusRestricted):
        return "restricted", "member" if status.is_member else "left"
    if isinstance(status, td.ChatMemberStatusMember):
        return "member", "member"
    return None


async def _member(client, row, own_id: str) -> Member | None:
    if not isinstance(row.member_id, td.MessageSenderUser) or not row.member_id.user_id:
        return None
    status = _role(row.status)
    if not status:
        return None
    uid = str(row.member_id.user_id)
    if uid == own_id:
        return Member(uid, "", "self", *status)
    user = await client.getUser(user_id=int(uid))
    if not isinstance(user, td.User) or str(user.id) != uid:
        return None
    if not isinstance(user.type, (td.UserTypeRegular, td.UserTypeBot)):
        return None
    kind = "bot" if isinstance(user.type, td.UserTypeBot) else "user"
    return Member(uid, " ".join(x for x in (user.first_name, user.last_name) if x), kind, *status)


async def update_member(client, policy: Policy, row, own_id: str):
    """Apply a direct member update. Explicit departure overrides an incomplete page."""
    if policy.mode != "active" or not policy.current() or not row:
        return
    chat = policy.key.chat_id
    clock = time.time()
    role = _role(row.status)
    if not role or not isinstance(row.member_id, td.MessageSenderUser):
        return
    uid = str(row.member_id.user_id)
    if uid == own_id and role[1] != "member":
        disable_group(chat)
        return
    with closing(db.get_conn()) as conn, conn:
        if not conn.execute("SELECT 1 FROM group_profiles WHERE chat_id=?", (chat,)).fetchone():
            return
        if role[1] != "member":
            conn.execute("""
                UPDATE chat_members SET member_status=?, last_seen=?, observed_via='update'
                WHERE chat_id=? AND user_id=?
            """, (role[1], clock, chat, uid))
            conn.execute("UPDATE group_profiles SET roster_complete=0, sync_due=0 WHERE chat_id=?", (chat,))
            return
    async with asyncio.timeout(5):
        member = await _member(client, row, own_id)
    if member and policy.current():
        with closing(db.get_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if policy.current(conn=conn):
                observe(conn, chat, member, source="update", observed=clock)
                conn.execute("UPDATE group_profiles SET roster_complete=0 WHERE chat_id=?", (chat,))


async def service_members(client, policy: Policy, content, author_id: str, own_id: str):
    """Recheck service messages against current status, including late arrivals."""
    if isinstance(content, td.MessageChatAddMembers):
        ids = content.member_user_ids or []
    elif isinstance(content, td.MessageChatDeleteMember):
        ids = [content.user_id]
    elif isinstance(content, (td.MessageChatJoinByLink, td.MessageChatJoinByRequest)):
        ids = [int(author_id)] if author_id.isdecimal() else []
    else:
        return
    for uid in ids[:PAGE_SIZE]:
        if not policy.current():
            return
        async with asyncio.timeout(5):
            row = await client.getChatMember(chat_id=int(policy.key.chat_id),
                                             member_id=td.MessageSenderUser(user_id=uid))
        if isinstance(row, td.ChatMember) and getattr(row.member_id, "user_id", None) == uid:
            await update_member(client, policy, row, own_id)


async def sync_page(client, policy: Policy, route: GroupRoute, own_id: str, *, size: int = PAGE_SIZE,
                    now: float | None = None) -> bool:
    """Commit a page and cursor together. A failed request never advances the cursor."""
    if not policy.current() or policy.mode != "active" or route.key != policy.key:
        return False
    chat = route.key.chat_id
    now = time.time() if now is None else now
    size = min(max(1, size), PAGE_SIZE)
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not policy.current(conn=conn):
            return False
        bind_route(conn, route)
        offset, started = conn.execute(
            "SELECT sync_offset, sync_started FROM group_profiles WHERE chat_id=?", (chat,),
        ).fetchone()
    if not offset:
        started = now
    # Use Telegram's total as a lower bound. Hidden members and search limits
    # make a short or even empty last page insufficient proof of completeness.
    total = route.member_count
    group_id = int(route.telegram_group_id)
    if route.kind == "basic_group":
        info = await client.getBasicGroupFullInfo(basic_group_id=group_id)
        if not isinstance(info, td.BasicGroupFullInfo):
            return False
        all_rows = info.members or []
        raw = all_rows[offset:offset + size]
        total = max(total, len(all_rows))
        hidden = False
    else:
        info = await client.getSupergroupFullInfo(supergroup_id=group_id)
        if not isinstance(info, td.SupergroupFullInfo) or not info.can_get_members or not policy.current():
            return False
        page = await client.getSupergroupMembers(supergroup_id=group_id, filter=None,
                                                offset=offset, limit=size)
        if not isinstance(page, td.ChatMembers):
            return False
        raw = (page.members or [])[:size]
        total = max(total, page.total_count or 0, info.member_count or 0)
        hidden = bool(info.has_hidden_members)
    resolved = []
    for row in raw:
        if not policy.current():
            return False
        member = await _member(client, row, own_id)
        if member is None and isinstance(row.member_id, td.MessageSenderUser):
            return False
        if member:
            resolved.append(member)
    position = offset + len(raw)
    finished = not raw or position >= MAX_VISIBLE or (total and position >= total)
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not policy.current(conn=conn):
            return False
        saved = conn.execute("SELECT sync_offset FROM group_profiles WHERE chat_id=?", (chat,)).fetchone()
        if not saved or saved[0] != offset:
            return False
        for member in resolved:
            if observe(conn, chat, member, source="roster", observed=started):
                conn.execute("UPDATE chat_members SET roster_seen=? WHERE chat_id=? AND user_id=?",
                             (started, chat, member.user_id))
        seen = conn.execute("""
            SELECT count(*) FROM chat_members WHERE chat_id=? AND roster_seen=? AND member_status='member'
        """, (chat, started)).fetchone()[0]
        known = conn.execute("""
            SELECT count(*) FROM chat_members WHERE chat_id=? AND member_status='member'
        """, (chat,)).fetchone()[0]
        complete = bool(finished and not hidden and total and total == seen == known)
        conn.execute("""
            UPDATE group_profiles SET member_count=?, sync_started=?, sync_offset=?, sync_due=?,
                roster_complete=? WHERE chat_id=?
        """, (total, started, 0 if finished else position, now + (REVISIT if finished else 20),
              complete, chat))
    return True


async def resolve_route(client, key: ConversationKey) -> GroupRoute | None:
    """Refresh permissions for an explicitly selected chat and topic."""
    chat = await get_chat(client, int(key.chat_id))
    topic = td.MessageTopicForum(forum_topic_id=int(key.topic_id)) if key.topic_id != "0" else None
    route = await group_route(client, chat, SimpleNamespace(chat_id=int(key.chat_id), topic_id=topic))
    if route and route.key == key and route.protected_content:
        # Also catch protection enabled while the process was offline, before a new group turn.
        from core.groups.media_worker import revoke_chat
        revoke_chat(key.chat_id)
    return route


async def run(controller):
    """At most one small page per chat per sweep, including chats without messages."""
    retry = {}
    while not controller.stopped:
        try:
            for key in configured_chats():
                policy = policy_for(key)
                if not policy or policy.mode != "active" or retry.get(key, 0) > time.time():
                    continue
                with closing(db.get_conn()) as conn:
                    due = conn.execute("SELECT sync_due FROM group_profiles WHERE chat_id=?",
                                       (key.chat_id,)).fetchone()
                if due and due[0] > time.time():
                    continue
                retry[key] = time.time() + 300
                async with asyncio.timeout(25):
                    route = await resolve_route(controller.bot.app, key)
                    if route and await sync_page(controller.bot.app, policy, route, str(controller.bot.me.id)):
                        retry.pop(key, None)
                await asyncio.sleep(0.25)
        except Exception as exc:
            log.warning("Group membership sync deferred (%s)", type(exc).__name__)
        await asyncio.sleep(20)
