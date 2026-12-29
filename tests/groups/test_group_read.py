"""Topic-scoped read receipts never follow the moving tail of a busy chat."""
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from pytdbot import types as td

from core import tg_adapter
from core.events import ConversationKey
from core.groups import context, dialog, focus, inbox


@pytest.fixture
def viewed(invitation, bot, database, telegram):
    with database:
        inbox.accept(database, replace(invitation.event, message_id="9"))
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    data = context.build(database, visit, visit.entry_seq, bot.me)
    topic = bot.app.getForumTopic.return_value
    topic.unread_count = 2
    topic.last_message = telegram(9)
    topic.last_read_inbox_message_id = 6
    bot.app.getMessages = AsyncMock(return_value=td.Messages(messages=[telegram(7), telegram(9)]))
    bot.app.viewMessages = AsyncMock(return_value=td.Ok())
    return data


async def test_exact_displayed_forum_ids(viewed, bot, database):
    assert not await bot.mark_group_read(viewed)
    bot.app.viewMessages.assert_not_called()
    with database:
        database.execute("BEGIN IMMEDIATE")
        assert dialog.commit_read(database, viewed, 400, bot.me)
    assert await bot.mark_group_read(viewed)
    bot.app.getMessages.assert_awaited_once_with(chat_id=-10, message_ids=[7, 9])
    params = bot.app.viewMessages.await_args.kwargs
    assert params["chat_id"] == -10 and params["message_ids"] == [7, 9]
    assert params["force_read"] is True
    assert isinstance(params["source"], td.MessageSourceForumTopicHistory)


async def test_backlog_and_new_arrival_do_not_move_the_display_boundary(viewed, bot, database, telegram):
    with database:
        assert dialog.commit_read(database, viewed, 400, bot.me)
    topic = bot.app.getForumTopic.return_value
    topic.unread_count, topic.last_message = 90, telegram(120)
    assert await bot.mark_group_read(viewed)
    assert bot.app.viewMessages.await_args.kwargs["message_ids"] == [7, 9]
    topic.last_read_inbox_message_id = 9
    assert not await bot.mark_group_read(viewed)
    bot.app.viewMessages.assert_awaited_once()


@pytest.mark.parametrize("converted", [False, True])
async def test_plain_group_and_forum_conversion(viewed, bot, telegram, converted):
    key = ConversationKey("-10")
    event = replace(viewed.seen[0], key=key)
    bot.app.getSupergroup.return_value.is_forum = converted
    bot.app.getMessages.return_value = td.Messages(messages=[telegram(7, topic_id=None)])
    result = await tg_adapter.mark_group_read(bot.app, key, [event], current=lambda: True)
    assert result is not converted
    if converted:
        bot.app.viewMessages.assert_not_called()
    else:
        args = bot.app.viewMessages.await_args.kwargs
        assert args["message_ids"] == [7] and isinstance(args["source"], td.MessageSourceChatHistory)


@pytest.mark.parametrize("reason", ["missing", "foreign", "switched", "unsupported", "left", "outgoing"])
async def test_no_guessing_on_gap_or_race(viewed, bot, database, telegram, reason):
    with database:
        database.execute("BEGIN IMMEDIATE")
        assert dialog.commit_read(database, viewed, 400, bot.me)
    if reason == "missing":
        bot.app.getMessages.return_value.messages[0] = None
    if reason == "foreign":
        bot.app.getMessages.return_value.messages[1].topic_id = td.MessageTopicForum(forum_topic_id=4)
    if reason == "outgoing":
        bot.app.getMessages.return_value.messages[1].is_outgoing = True
    if reason == "left":
        bot.app.getSupergroup.return_value.status = td.ChatMemberStatusLeft()
    if reason == "switched":
        async def changed(**kwargs):
            focus.leave(viewed.visit.generation, "switched")
            return td.Messages(messages=[telegram(7), telegram(9)])
        bot.app.getMessages.side_effect = changed
    if reason == "unsupported":
        del bot.app.getMessages
    assert not await bot.mark_group_read(viewed)
    bot.app.viewMessages.assert_not_called()
    assert database.execute("SELECT count(*) FROM group_seen").fetchone()[0] == 2


async def test_wrong_topic_blocked_before_lookup(viewed, bot):
    other = replace(viewed.seen[0], key=ConversationKey("-10", "4"))
    assert not await tg_adapter.mark_group_read(bot.app, viewed.visit.key, [other], current=lambda: True)
    bot.app.getForumTopic.assert_not_called()


async def test_activity_only_after_published_group_read(viewed,bot,database):
    from core import action_journal
    with database:
        assert dialog.commit_read(database,viewed,400,bot.me)
    assert 'прочитанными' not in action_journal.get_journal_context()  # internal seen alone
    bot.app.viewMessages.return_value=td.Error(code=400,message='synthetic failure')
    assert not await bot.mark_group_read(viewed)
    assert 'прочитанными' not in action_journal.get_journal_context()
    bot.app.viewMessages.return_value=td.Ok()
    assert await bot.mark_group_read(viewed)
    assert await bot.mark_group_read(viewed) # same confirmed boundary: dedup
    assert [tuple(r) for r in database.execute("SELECT chat_id,topic_id,message_id FROM action_journal WHERE kind='read'")]==[('-10','3','7'),('-10','3','9')]
    activity=action_journal.get_journal_context()
    assert activity.count('Отметила прочитанными 2 новых сообщения.')==1 and 'alpha / topic' in activity
