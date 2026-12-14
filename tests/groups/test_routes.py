"""Telegram must supply the destination. ID signs carry no routing authority."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pytdbot import types as td

from core import db
from core.events import ConversationKey, GroupRoute
from core.groups.schema import bind_route
from core.tg_adapter import group_route


def test_repeated_init_keeps_legacy_data_and_topic_identity(database, group):
    db.ensure_chat_exists("-9", "legacy")
    with database:
        bind_route(database, GroupRoute(ConversationKey("-10", "4"), "forum", "77"))
    db.init_db()
    db.init_db()
    assert database.execute("SELECT chat_kind FROM chats WHERE chat_id='-9'").fetchone()[0] == "private"
    assert [tuple(r) for r in database.execute(
        "SELECT topic_id, name FROM group_topics ORDER BY topic_id")] == [("3", "topic"), ("4", "")]
    with pytest.raises(ValueError):
        bind_route(database, GroupRoute(ConversationKey("-9"), "basic_group", "21"))
    with pytest.raises(ValueError):
        bind_route(database, GroupRoute(group, "forum", "22"))


async def test_verified_forum_and_missing_topics(forum):
    chat = forum.getChat.return_value
    msg = td.Message(chat_id=chat.id, topic_id=td.MessageTopicForum(forum_topic_id=3))
    route = await group_route(forum, chat, msg)
    assert route.key == ConversationKey("-10", "3")
    assert route.can_send
    for topic in (None, td.MessageTopicThread(), td.MessageTopicForum(forum_topic_id=4)):
        assert await group_route(forum, chat, td.Message(chat_id=chat.id, topic_id=topic)) is None
    forum.getForumTopic.return_value.info.is_closed = True
    assert await group_route(forum, chat, msg) is None
    forum.getForumTopic.return_value = td.Error(code=403)
    assert await group_route(forum, chat, msg) is None


async def test_reject_channels_unknown_and_lost_membership(forum):
    msg = td.Message(chat_id=1)
    for info in (None, td.ChatTypeSecret(), td.ChatTypePrivate(),
                 td.ChatTypeSupergroup(is_channel=True, supergroup_id=77)):
        assert await group_route(forum, td.Chat(id=1, type=info), msg) is None
    forum.getSupergroup.assert_not_called()
    forum.getSupergroup.return_value.status = td.ChatMemberStatusLeft()
    assert await group_route(forum, forum.getChat.return_value, td.Message(chat_id=-10)) is None


async def test_plain_group_and_upgrade_require_telegram_link(database, forum):
    chat = td.Chat(id=1, title="alpha", type=td.ChatTypeBasicGroup(basic_group_id=21))
    client = SimpleNamespace(getBasicGroup=AsyncMock(return_value=td.BasicGroup(
        id=21, is_active=True, status=td.ChatMemberStatusMember())))
    route = await group_route(client, chat, td.Message(chat_id=1, topic_id=td.MessageTopicThread()))
    assert route.key == ConversationKey("1")
    assert not route.can_send
    forum.getSupergroup.return_value.is_forum = False
    new = forum.getChat.return_value
    new.title = chat.title
    with database:
        bind_route(database, route)
        for previous in (22, 21, None):
            content = td.MessageChatUpgradeFrom(basic_group_id=previous) if previous else None
            migrated = await group_route(forum, new, td.Message(chat_id=-10, content=content))
            bind_route(database, migrated)
            result = database.execute(
                "SELECT migrated_from FROM group_profiles WHERE chat_id='-10'").fetchone()
            assert result[0] == (None if previous == 22 else "1")
