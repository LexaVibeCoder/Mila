"""Conservative external receipts. No whole-chat read on entry or brush-off."""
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
    bot.app.getForumTopicHistory = AsyncMock(return_value=td.Messages(messages=[telegram(9), telegram(7)]))
    bot.app.viewMessages = AsyncMock(return_value=td.Ok())
    return data


async def test_exact_displayed_forum_suffix(viewed, bot, database):
    assert not await bot.mark_group_read(viewed)
    bot.app.viewMessages.assert_not_called()
    with database:
        database.execute("BEGIN IMMEDIATE")
        assert dialog.commit_read(database, viewed, 400, bot.me)
    assert await bot.mark_group_read(viewed)
    bot.app.getForumTopicHistory.assert_awaited_once()
    params = bot.app.viewMessages.await_args.kwargs
    assert params["chat_id"] == -10 and params["message_ids"] == [7, 9]
    assert isinstance(params["source"], td.MessageSourceForumTopicHistory)


@pytest.mark.parametrize("reason", ["missing", "foreign", "switched", "unsupported"])
async def test_no_guessing_on_gap_or_race(viewed, bot, database, telegram, reason):
    with database:
        database.execute("BEGIN IMMEDIATE")
        assert dialog.commit_read(database, viewed, 400, bot.me)
    if reason == "missing":
        bot.app.getForumTopicHistory.return_value.messages.insert(1, telegram(8))
    if reason == "foreign":
        bot.app.getForumTopicHistory.return_value.messages[1].topic_id = td.MessageTopicForum(forum_topic_id=4)
    if reason == "switched":
        async def changed(**kwargs):
            focus.leave(viewed.visit.generation, "switched")
            return td.Messages(messages=[telegram(9), telegram(7)])
        bot.app.getForumTopicHistory.side_effect = changed
    if reason == "unsupported":
        del bot.app.getForumTopicHistory
    assert not await bot.mark_group_read(viewed)
    bot.app.viewMessages.assert_not_called()
    assert database.execute("SELECT count(*) FROM group_seen").fetchone()[0] == 2


async def test_wrong_topic_blocked_before_lookup(viewed, bot):
    other = replace(viewed.seen[0], key=ConversationKey("-10", "4"))
    assert not await tg_adapter.mark_group_read(bot.app, viewed.visit.key, [other], current=lambda: True)
    bot.app.getForumTopic.assert_not_called()
