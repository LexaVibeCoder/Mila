"""One-way delivery journal, slow mode, failure, cancellation and late receipts."""
import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from pytdbot import types as td

from core import delivery
from core.groups import outbox, queue


@pytest.fixture
def plan(invitation, bot, monkeypatch):
    monkeypatch.setattr(delivery.random, "uniform", lambda *_: 0)
    bot.app.sendChatAction = AsyncMock(return_value=td.Ok())
    notice = bot.groups.notices.take()
    return delivery.plan_brush_off(bot.groups, notice, {"chat_alias": notice.alias, "text": "line"})


async def test_pending_confirmed_once(plan, telegram, bot, database):
    pending = telegram(-5, sending_state=td.MessageSendingStatePending())
    bot.app.sendMessage = AsyncMock(return_value=pending)
    for _ in range(2):
        assert await delivery.deliver_group(bot.groups, plan) == "pending"
    wrong = td.UpdateMessageSendSucceeded(message=telegram(22, is_outgoing=True, topic_id=None), old_message_id=-5)
    assert outbox.acknowledge(wrong) == "pending"
    receipt = td.UpdateMessageSendSucceeded(message=telegram(22, is_outgoing=True), old_message_id=-5)
    assert outbox.acknowledge(receipt) == "confirmed"
    assert outbox.acknowledge(receipt) == "confirmed"
    assert await delivery.deliver_group(bot.groups, plan) == "confirmed"
    bot.app.sendMessage.assert_awaited_once()
    row = database.execute("SELECT * FROM group_sends").fetchone()
    assert row["temporary_id"] == "-5" and row["confirmed_id"] == "22"


async def test_unknown_does_not_repeat(plan, bot, database):
    bot.app.sendMessage = AsyncMock(side_effect=TimeoutError())
    assert await delivery.deliver_group(bot.groups, plan) == "unknown"
    assert await delivery.deliver_group(bot.groups, plan) == "unknown"
    bot.app.sendMessage.assert_awaited_once()
    assert not database.execute("SELECT 1 FROM chunks").fetchone()


async def test_partial_never_restarts_or_continues(plan, bot, telegram, database, monkeypatch):
    focus = (*plan.key.ids, 9)
    monkeypatch.setattr(queue, "focus_snapshot", lambda: focus)
    plan = replace(plan, focus=focus, parts=("a", "b", "c"), via="reply_in_group",
                   parent=plan.seen[0], notice=None)
    reply = td.MessageReplyToMessage(chat_id=-10, message_id=7)
    bot.app.sendMessage = AsyncMock(side_effect=[telegram(8, reply_to=reply), td.Error(code=400)])
    assert await delivery.deliver_group(bot.groups, plan) == "partial"
    assert await delivery.deliver_group(bot.groups, plan) == "partial"
    assert bot.app.sendMessage.await_count == 2
    first, second = bot.app.sendMessage.await_args_list
    assert first.kwargs["reply_to"].message_id == 7 and second.kwargs["reply_to"] is None
    assert second.kwargs["topic_id"].forum_topic_id == 3
    assert [r[0] for r in database.execute("SELECT status FROM group_sends ORDER BY part")] == ["confirmed", "failed"]


async def test_late_error_even_after_cancel(plan, bot, telegram, database):
    async def cancel(**kwargs):
        pending = td.MessageSendingStatePending(sending_id=kwargs["options"].sending_id)
        await bot.handle_new_message(bot.app, telegram(-9, is_outgoing=True, sending_state=pending))
        raise asyncio.CancelledError

    bot.app.sendMessage = AsyncMock(side_effect=cancel)
    with pytest.raises(asyncio.CancelledError):
        await delivery.deliver_group(bot.groups, plan)
    assert outbox.previous(plan.turn_id) == "pending"
    failed = td.UpdateMessageSendFailed(message=telegram(-9, is_outgoing=True), old_message_id=-9,
                                        error=td.Error(code=429, message="retry after 9"))
    assert outbox.acknowledge(failed, failed=True) == "rate_limited"
    assert outbox.paused(database, "-10")
    assert await delivery.deliver_group(bot.groups, plan) == "rate_limited"
    bot.app.sendMessage.assert_awaited_once()


async def test_slow_mode_checked_before_typing(plan, bot, database):
    bot.app.getSupergroup.return_value.is_slow_mode_enabled = True
    bot.app.getSupergroupFullInfo = AsyncMock(return_value=td.SupergroupFullInfo(slow_mode_delay_expires_in=7))
    bot.app.sendMessage = AsyncMock()
    assert await delivery.deliver_group(bot.groups, plan) == "rate_limited"
    bot.app.sendChatAction.assert_not_called()
    bot.app.sendMessage.assert_not_called()
    assert outbox.paused(database, "-10")


async def test_remove_restore_never_reuses_already_granted_old_send(plan,bot,database,api):
    bot.app.sendMessage=AsyncMock()
    removed=await api.delete('-10',params={'expected_version':1})
    assert removed.is_success
    restored=await api.post('-10/restore',json={'expected_version':removed.json()['version']})
    assert restored.is_success
    assert await delivery.deliver_group(bot.groups,plan)=='cancelled'
    bot.app.sendMessage.assert_not_called()
    assert not database.execute('SELECT 1 FROM group_sends').fetchone()
