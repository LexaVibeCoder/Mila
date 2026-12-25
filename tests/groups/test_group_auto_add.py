"""Automatic admission never joins Telegram groups or bypasses existing controls."""
import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from pytdbot import types as td

from core.events import ConversationKey
from core.groups import inbox
from core.groups.policy import GroupOptions, configure_group, policy_for


async def test_auto_add_first_event_once(runtime, database, bot, telegram):
    runtime.set_group_defaults({"mode": "active", "external": True, "auto_add": True})
    bot.groups.on_candidate = AsyncMock()
    await asyncio.gather(*(bot.handle_new_message(bot.app, telegram(mid, date=int(time.time())+1)) for mid in (11, 12, 12)))
    key = ConversationKey("-10", "3")
    policy = policy_for(key)
    assert policy.active and policy.options.initiative and policy.permits("main")
    assert policy.options.topics == ["3"] and policy.options.sends_per_minute is None
    assert not policy.permits("media")
    assert len(inbox.timeline(database, key)) == 2
    assert bot.groups.on_candidate.await_count == 2
    assert tuple(database.execute("SELECT version,auto_first_message FROM group_access").fetchone()) == (1, "11")
    assert policy_for(ConversationKey("-10", "7")) is None
    await bot.handle_new_message(bot.app, telegram(1, date=123))
    assert not inbox.message(database, key, "1")  # delayed delivery from before enrollment

    # A legacy toggle sent by a stale frontend is ignored on both read and save.
    configure_group("-10", GroupOptions(**policy.options.model_dump(), journal_details=False))
    assert "journal_details" not in database.execute("SELECT options FROM group_access").fetchone()[0]
    configure_group("-10", GroupOptions())
    await bot.handle_new_message(bot.app, telegram(13, date=int(time.time())+1))
    assert not policy_for(key) and bot.groups.on_candidate.await_count == 2


@pytest.mark.parametrize("blocked", ["global", "shadow", "manual", "outgoing", "channel", "member_left", "closed_topic", "private", "preexisting"])
async def test_uneligible_updates_do_not_create_rows(runtime, database, bot, telegram, blocked):
    runtime.set_group_defaults({"mode": {"global": "off", "shadow": "shadow"}.get(blocked, "active"),
                                "external": True, "auto_add": blocked != "manual"})
    if blocked == "member_left":
        bot.app.getSupergroup.return_value.status = td.ChatMemberStatusLeft()
    if blocked == "closed_topic":
        bot.app.getForumTopic.return_value.info.is_closed = True
    if blocked == "private":
        bot.app.getChat.return_value = td.Chat(id=101, type=td.ChatTypePrivate(user_id=101))
    msg = telegram(1, date=123 if blocked == "preexisting" else int(time.time())+1, is_outgoing=blocked == "outgoing", is_channel_post=blocked == "channel",
                   chat_id=101 if blocked == "private" else -10)
    await bot.groups.resolve(bot.app, msg)
    assert not database.execute("SELECT 1 FROM group_access").fetchone()
    assert not database.execute("SELECT 1 FROM group_inbox").fetchone()


@pytest.mark.parametrize("action", ["disable", "stop", "delete", "edit"])
async def test_race_during_verification_drops_admission(runtime, database, bot, telegram, action):
    runtime.set_group_defaults({"mode": "active", "external": True, "auto_add": True})
    started, finish = asyncio.Event(), asyncio.Event()

    async def lookup(**kwargs):
        started.set()
        await finish.wait()
        return bot.app.getSupergroup.return_value

    bot.app.getSupergroup.side_effect = lookup
    task = asyncio.create_task(bot.groups.resolve(bot.app, telegram(7, date=int(time.time())+1)))
    await asyncio.wait_for(started.wait(), 2)
    if action == "disable":
        runtime.set_group_defaults({"mode": "active", "external": True, "auto_add": False})
    elif action == "stop":
        configure_group("-10", GroupOptions())
    elif action == "delete":
        bot.groups.delete(td.UpdateDeleteMessages(chat_id=-10, message_ids=[7], is_permanent=True))
    else:
        bot.groups.edit(td.UpdateMessageContent(chat_id=-10, message_id=7,
                        new_content=td.MessageText(text=td.FormattedText(text="beta"))))
    finish.set()
    await task
    assert not database.execute("SELECT 1 FROM group_access WHERE mode!='off'").fetchone()
    assert not database.execute("SELECT 1 FROM group_inbox").fetchone()
    assert not bot.groups._pending
