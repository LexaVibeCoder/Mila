"""Real Telegram classes, synthetic IDs and no session or external calls."""
import asyncio
from unittest.mock import AsyncMock

from pytdbot import types as td

from core.groups import inbox
from core.groups.normalize import normalize
from core.groups.policy import GroupOptions, configure_group, policy_for


def test_caption_and_utf16_addresses(group, telegram):
    caption = td.FormattedText(text="😀 @One @two abc", entities=[
        td.TextEntity(offset=3, length=4, type=td.TextEntityTypeMention()),
        td.TextEntity(offset=8, length=4, type=td.TextEntityTypeBlockQuote()),
        td.TextEntity(offset=8, length=4, type=td.TextEntityTypeMention()),
        td.TextEntity(offset=13, length=3, type=td.TextEntityTypeMentionName(user_id=42)),
    ])
    event = normalize(group, telegram(content=td.MessagePhoto(caption=caption), media_album_id=12,
                                      reply_to=td.MessageReplyToMessage(chat_id=-10, message_id=4)), "42")
    assert event.usernames == ("one",) and event.mentions == ("42",)
    assert event.quoted and event.album_id == "12" and event.kind == "photo"
    assert event.parent_id == "4" and event.text == caption.text
    external = normalize(group, telegram(reply_to=td.MessageReplyToMessage(chat_id=-11, message_id=4)), "42")
    assert not external.parent_id


async def test_register_before_sender_lookup_and_edit_delete(bot, telegram, enabled, database):
    group = enabled.key
    bot.groups.on_candidate = AsyncMock()

    async def lookup(**kwargs):
        assert inbox.message(database, group, "1").author_kind == "unknown"
        return td.User(id=101, type=td.UserTypeRegular(), first_name="user-1")

    bot.app.getUser.side_effect = lookup
    await bot.handle_new_message(bot.app, telegram())
    await bot.handle_new_message(bot.app, telegram())
    assert bot.app.getUser.await_count == 1
    assert bot.groups.on_candidate.await_count == 1
    assert not bot.handle_text_message.await_count
    event = inbox.message(database, group, "1")
    assert event.candidate and event.author_name == "user-1"
    bot.groups.edit(td.UpdateMessageContent(chat_id=-10, message_id=1,
                    new_content=td.MessageText(text=td.FormattedText(text="beta"))))
    assert inbox.message(database, group, "1").text == "beta"
    assert not inbox.current(database, event)
    bot.groups.delete(td.UpdateDeleteMessages(chat_id=-10, message_ids=[1], from_cache=True))
    assert inbox.message(database, group, "1")
    bot.groups.delete(td.UpdateDeleteMessages(chat_id=-10, message_ids=[1], is_permanent=True))
    await bot.handle_new_message(bot.app, telegram())
    assert not inbox.timeline(database, group)
    assert bot.groups.on_candidate.await_count == 1
    assert not database.execute("SELECT 1 FROM chunks").fetchone()


async def test_only_confirmed_humans_raise_attention(bot, telegram, enabled, database):
    bot.groups.on_candidate = AsyncMock()
    bot.app.getUser.return_value = td.User(id=101, type=td.UserTypeBot())
    await bot.handle_new_message(bot.app, telegram())
    await bot.handle_new_message(bot.app, telegram(2, sender_id=td.MessageSenderChat(chat_id=-50)))
    await bot.handle_new_message(bot.app, telegram(3, is_outgoing=True, sender_id=td.MessageSenderUser(user_id=42)))
    bot.app.getUser.return_value = td.User(id=101, type=td.UserTypeRegular())
    await bot.handle_new_message(bot.app, telegram(4, content=td.MessageChatChangeTitle(title="beta")))
    await bot.handle_new_message(bot.app, telegram(5, forward_info=td.MessageForwardInfo(
        origin=td.MessageOriginChannel(chat_id=-7))))
    events = inbox.timeline(database, enabled.key)
    assert [r.author_kind for r in events] == ["bot", "chat", "self", "user", "user"]
    assert events[3].service and events[4].forwarded
    bot.groups.on_candidate.assert_not_awaited()


async def test_delete_while_resolving_does_not_resurrect_message(bot, telegram, enabled, database):
    gate = asyncio.Event()

    async def delay(**kwargs):
        await gate.wait()
        return bot.app.getChat.return_value

    bot.app.getChat.side_effect = delay
    pending = asyncio.create_task(bot.handle_new_message(bot.app, telegram()))
    await asyncio.sleep(0)
    bot.groups.delete(td.UpdateDeleteMessages(chat_id=-10, message_ids=[1], is_permanent=True))
    gate.set()
    await pending
    assert not inbox.timeline(database, enabled.key)
    assert not bot.groups._pending
    bot.app.getUser.assert_not_awaited()


async def test_off_mute_shadow_and_shutdown(bot, telegram, runtime, database):
    bot.groups.on_candidate = AsyncMock()
    await bot.handle_new_message(bot.app, telegram())
    bot.app.getSupergroup.assert_not_awaited()
    assert not database.execute("SELECT 1 FROM chats").fetchone()
    runtime.set_group_defaults({"mode": "active"})
    configure_group("-10", GroupOptions(mode="shadow", topics=["3"]))
    await bot.handle_new_message(bot.app, telegram(2))
    assert not database.execute("SELECT 1 FROM chats").fetchone()
    assert not database.execute("SELECT 1 FROM group_inbox").fetchone()
    assert len(bot.groups.stores.shadow) == 1
    configure_group("-10", GroupOptions(mode="active", topics=["3"], mute_until=10**10))
    await bot.handle_new_message(bot.app, telegram(3))
    assert bot.groups.on_candidate.await_count == 1
    assert database.execute("SELECT message_id FROM group_inbox").fetchone()[0] == "3"
    task = bot.groups.spawn(asyncio.Event().wait())
    await bot.groups.close()
    assert task.cancelled() and not bot.groups.stores.shadow


async def test_edit_before_registration_and_access_revoked_during_lookup(bot, telegram, enabled, database):
    gate = asyncio.Event()

    async def delay(**kwargs):
        await gate.wait()
        return bot.app.getChat.return_value

    bot.app.getChat.side_effect = delay
    pending = asyncio.create_task(bot.handle_new_message(bot.app, telegram()))
    await asyncio.sleep(0)
    bot.groups.edit(td.UpdateMessageContent(chat_id=-10, message_id=1,
                    new_content=td.MessageText(text=td.FormattedText(text="updated"))))
    gate.set()
    await pending
    assert inbox.message(database, enabled.key, "1").text == "updated"
    assert not bot.groups._pending
    gate.clear()
    pending = asyncio.create_task(bot.handle_new_message(bot.app, telegram(2)))
    await asyncio.sleep(0)
    configure_group("-10", GroupOptions())
    gate.set()
    await pending
    assert not inbox.message(database, enabled.key, "2")
    assert policy_for(enabled.key) is None
