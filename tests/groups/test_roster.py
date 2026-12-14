"""Checkpointing and partial membership visibility with real TDLib objects."""
from unittest.mock import AsyncMock

from pytdbot import types as td

from core import db
from core.events import GroupRoute
from core.groups import roster
from core.groups.members import Member, member_row, observe


def entry(uid, status=None):
    return td.ChatMember(member_id=td.MessageSenderUser(user_id=uid),
                         status=status or td.ChatMemberStatusMember())


def prepare(forum, total, hidden=False):
    forum.getSupergroupFullInfo = AsyncMock(return_value=td.SupergroupFullInfo(
        member_count=total, can_get_members=True, has_hidden_members=hidden))
    forum.getSupergroupMembers = AsyncMock()
    forum.getUser = AsyncMock(side_effect=lambda user_id: td.User(
        id=user_id, first_name=f"user-{user_id}", type=td.UserTypeRegular()))


def progress(database):
    return tuple(database.execute("SELECT sync_offset, roster_complete FROM group_profiles").fetchone())


async def test_page_resume_failure_and_membership_events(enabled, forum, database):
    route = GroupRoute(enabled.key, "forum", "77", member_count=3)
    prepare(forum, 3)
    request = forum.getSupergroupMembers
    request.return_value = td.ChatMembers(total_count=3, members=[entry(101), entry(102)])
    assert await roster.sync_page(forum, enabled, route, "42", size=2, now=10)
    assert progress(database) == (2, 0)
    db.init_db()
    request.return_value = td.Error(code=429)
    assert not await roster.sync_page(forum, enabled, route, "42", size=2, now=20)
    assert progress(database) == (2, 0)
    request.return_value = td.ChatMembers(total_count=3, members=[entry(103)])
    assert await roster.sync_page(forum, enabled, route, "42", size=2, now=30)
    assert request.await_args.kwargs["offset"] == 2
    assert progress(database) == (0, 1)
    await roster.update_member(forum, enabled, entry(103, td.ChatMemberStatusAdministrator()), "42")
    assert member_row(database, "-10", "103")["role"] == "admin"
    await roster.update_member(forum, enabled, entry(103, td.ChatMemberStatusLeft()), "42")
    assert member_row(database, "-10", "103")["member_status"] == "left"
    assert progress(database) == (0, 0)
    await roster.update_member(forum, enabled, entry(42, td.ChatMemberStatusLeft()), "42")
    assert not enabled.current()


async def test_partial_roster_is_not_departure_or_complete(enabled, forum, database):
    route = GroupRoute(enabled.key, "forum", "77", member_count=2)
    prepare(forum, 2, hidden=True)
    with database:
        observe(database, "-10", Member("108", "known"), source="message")
    forum.getSupergroupMembers.return_value = td.ChatMembers(total_count=2, members=[entry(101), entry(102)])
    assert await roster.sync_page(forum, enabled, route, "42", now=30)
    assert member_row(database, "-10", "108")["member_status"] == "member"
    assert progress(database) == (0, 0)
    assert not db.get_available_chats()


async def test_basic_group_limits_and_rechecks_revocation(enabled, forum, database):
    from core.events import ConversationKey
    from core.groups.policy import configure_group, GroupOptions, policy_for

    configure_group("-20", GroupOptions(mode="active"))
    route = GroupRoute(ConversationKey("-20"), "basic_group", "22", member_count=2)
    policy = policy_for(route.key)
    forum.getBasicGroupFullInfo = AsyncMock(return_value=td.BasicGroupFullInfo(members=[entry(42), entry(101)]))
    assert await roster.sync_page(forum, policy, route, "42", size=1, now=10)
    assert member_row(database, "-20", "42")["member_kind"] == "self"

    async def revoke(user_id):
        configure_group("-20", GroupOptions())
        return td.User(id=user_id, type=td.UserTypeRegular())

    forum.getUser = revoke
    assert not await roster.sync_page(forum, policy, route, "42", size=1, now=20)
    assert not member_row(database, "-20", "101")


async def test_service_event_uses_current_member_not_stale_content(enabled, forum, database):
    prepare(forum, 1)
    forum.getChatMember = AsyncMock(return_value=entry(101, td.ChatMemberStatusAdministrator()))
    await roster.service_members(forum, enabled, td.MessageChatDeleteMember(user_id=101), "102", "42")
    assert member_row(database, "-10", "101")["role"] == "admin"
