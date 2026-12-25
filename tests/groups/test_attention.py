"""Structured mentions and exact reply targets bypass background inference."""
import time
from unittest.mock import AsyncMock, Mock

from pytdbot import types as td

from core.groups.policy import GroupOptions, configure_group
from core.sleep import state


def mention(text="@Test_Account", kind=None):
    return td.MessageText(text=td.FormattedText(text=text, entities=[
        td.TextEntity(type=kind or td.TextEntityTypeMention(), offset=0, length=len(text)),
    ]))


async def test_direct_mention_priority_and_edit(bot, enabled, telegram):
    controller = bot.groups
    controller.notify, controller.background = Mock(), Mock()
    for mid, content in enumerate([mention(), mention("user-1", td.TextEntityTypeMentionName(user_id=42))], 1):
        await bot.handle_new_message(bot.app, telegram(mid, content=content))
        signal = controller.notify.call_args.args[0]
        assert signal.reason == "mention" and signal.valid(controller)
    assert controller.notify.call_count == 2
    controller.background.assert_not_called()
    controller.edit(td.UpdateMessageContent(chat_id=-10, message_id=2,
                    new_content=td.MessageText(text=td.FormattedText(text="beta"))))
    assert not signal.valid(controller)
    named = controller.notify.call_args_list[0].args[0]
    bot.me.usernames.active_usernames = ["new"]
    assert not named.valid(controller)


async def test_plain_names_quotes_and_forwards_get_no_priority(enabled, bot, telegram):
    bot.groups.notify, bot.groups.background = Mock(), Mock()
    quoted = mention()
    quoted.text.entities.append(td.TextEntity(type=td.TextEntityTypeBlockQuote(), offset=0, length=13))
    cases = [telegram(1, content=quoted), telegram(2, content=mention(), forward_info=td.MessageForwardInfo()),
             telegram(3, content=td.MessageText(text=td.FormattedText(text="@Test_Account"))),
             telegram(4, content=mention("@Other"))]
    for event in cases:
        await bot.handle_new_message(bot.app, event)
    bot.groups.notify.assert_not_called()
    assert bot.groups.background.call_count == len(cases)


async def test_parent_request_bounded_and_topic_verified(enabled, bot, telegram):
    bot.groups.notify, bot.groups.background = Mock(), Mock()
    parent = telegram(1, is_outgoing=True, sender_id=td.MessageSenderUser(user_id=42))
    bot.app.getMessage = AsyncMock(return_value=parent)
    reply = td.MessageReplyToMessage(chat_id=-10, message_id=1)
    await bot.handle_new_message(bot.app, telegram(2, reply_to=reply))
    bot.app.getMessage.assert_awaited_once_with(chat_id=-10, message_id=1)
    signal = bot.groups.notify.call_args.args[0]
    assert signal.reason == "reply_to_self" and signal.valid(bot.groups)
    bot.groups.delete(td.UpdateDeleteMessages(chat_id=-10, message_ids=[1], is_permanent=True))
    assert not signal.valid(bot.groups)
    await bot.handle_new_message(bot.app, telegram(3, reply_to=reply))
    assert bot.app.getMessage.await_count == 1
    parent.topic_id = td.MessageTopicForum(forum_topic_id=4)
    parent.id = 4
    reply.message_id = 4
    await bot.handle_new_message(bot.app, telegram(5, reply_to=reply))
    assert bot.app.getMessage.await_count == 2
    assert bot.groups.notify.call_count == 1


async def test_local_parent_and_sleep_mute_block_new_attention(enabled, bot, telegram):
    bot.groups.notify, bot.groups.background = Mock(), Mock()
    bot.app.getMessage = AsyncMock()
    parent = telegram(1, is_outgoing=True, sender_id=td.MessageSenderUser(user_id=42))
    await bot.handle_new_message(bot.app, parent)
    await bot.handle_new_message(bot.app, telegram(2, reply_to=td.MessageReplyToMessage(chat_id=-10, message_id=1)))
    bot.app.getMessage.assert_not_awaited()
    signal = bot.groups.notify.call_args.args[0]
    assert signal.reason == "reply_to_self"
    state.set_state(state.SleepState.SLEEPING)
    assert not signal.valid(bot.groups)
    await bot.handle_new_message(bot.app, telegram(3, content=mention()))
    state.set_state(state.SleepState.AWAKE)
    configure_group("-10", GroupOptions(mode="active", topics=["3"], mute_until=10**10))
    await bot.handle_new_message(bot.app, telegram(4, content=mention()))
    assert bot.groups.notify.call_count == 1
    bot.groups.background.assert_not_called()


async def test_auto_enrollment_does_not_fetch_pre_opt_in_parent(runtime, database, bot, telegram):
    from core.groups import inbox
    from core.events import ConversationKey
    from core.groups.policy import policy_for

    runtime.set_group_defaults({"mode": "active", "external": True, "auto_add": True})
    bot.groups.notify, bot.groups.background = Mock(), Mock()
    bot.app.getMessage = AsyncMock(return_value=telegram(
        1, is_outgoing=True, sender_id=td.MessageSenderUser(user_id=42)))
    await bot.handle_new_message(bot.app, telegram(
        11, date=int(time.time())+1, reply_to=td.MessageReplyToMessage(chat_id=-10, message_id=1)))
    key = ConversationKey("-10", "3")
    assert policy_for(key).first_message == 11
    bot.app.getMessage.assert_not_awaited()
    bot.groups.notify.assert_not_called()
    signal = bot.groups.background.call_args.args[0]
    assert signal.reason == "background" and not signal.event.parent_author
    assert not inbox.message(database, key, "11").parent_author
    assert inbox.message(database, key, "1") is None
