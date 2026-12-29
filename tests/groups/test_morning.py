"""One bounded, consent-checked overview, without reading or responding during sleep."""
import asyncio
import json
import time
from unittest.mock import AsyncMock, Mock

import pytest
from pytdbot import types as td

from core.groups import focus, inbox, models, morning
from core.groups.policy import GroupOptions, configure_group
from core.sleep import state


def address(telegram, mid, age=0):
    return telegram(mid, date=int(time.time()-age), content=td.MessageText(text=td.FormattedText(
        text="synthetic-marker", entities=[td.TextEntity(offset=0, length=4, type=td.TextEntityTypeMentionName(
            user_id=42))])))


async def sleep_and_receive(bot, telegram, count=1, age=0):
    assert state.set_state(state.SleepState.SLEEPING, session_id="night")
    bot.groups.background = Mock()
    bot.groups.notify = Mock()
    bot.app.getMessage = AsyncMock()
    bot.app.viewMessages = AsyncMock()
    bot.app.sendMessage = AsyncMock()
    for i in range(count):
        await bot.groups.resolve(bot.app, address(telegram, i+10, age))
    await bot.groups.resolve(bot.app, telegram(20, date=int(time.time())))
    assert not await morning.review(bot.groups)
    bot.groups.notify.assert_not_called()
    bot.groups.background.assert_not_called()
    bot.app.viewMessages.assert_not_called()
    bot.app.sendMessage.assert_not_called()
    bot.app.getMessage.assert_not_called()


async def test_sleep_closes_visit_and_one_compact_wake_notice(invitation, bot, database, telegram, monkeypatch):
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    await sleep_and_receive(bot, telegram, count=8)
    assert not visit.current()
    assert database.execute("SELECT exit_reason FROM group_visits").fetchone()[0] == "sleep"
    assert database.execute("SELECT count(*) FROM group_missed").fetchone()[0] == morning.PER_TOPIC
    assert not database.execute("SELECT 1 FROM group_calls").fetchone()
    assert not database.execute("SELECT 1 FROM group_seen").fetchone()
    assert not database.execute("SELECT 1 FROM group_notices").fetchone()
    state.set_state(state.SleepState.AWAKE)
    answer = AsyncMock(return_value={"content": ""})
    monkeypatch.setattr(models, "complete", answer)
    assert await morning.review(bot.groups)
    assert not await morning.review(bot.groups)
    messages, tools, _ = answer.await_args.args
    assert json.loads(messages[-1]["content"])["chat_label"] == "Группа · alpha"
    assert len(json.loads(messages[-1]["content"])["missed"]) == morning.PER_TOPIC
    assert "synthetic-marker" not in str(messages)
    assert [t["function"]["name"] for t in tools] == ["enter_dialog"]
    answer.assert_awaited_once()
    bot.app.getMessage.assert_not_called()
    assert not focus.active()


@pytest.mark.parametrize("reason", ["mute", "delete", "edit", "old", "lost", "off"])
async def test_unavailable_never_wakes_or_replays(enabled, bot, database, telegram, reason, monkeypatch):
    await sleep_and_receive(bot, telegram, age=morning.MAX_AGE+100 if reason == "old" else 0)
    state.set_state(state.SleepState.AWAKE)
    answer = AsyncMock()
    monkeypatch.setattr(models, "complete", answer)
    if reason == "mute":
        configure_group("-10", enabled.options.model_copy(update={"mute_until": time.time()+60}))
        configure_group("-10", enabled.options)
    if reason == "off":
        configure_group("-10", GroupOptions())
    if reason == "delete":
        with database:
            inbox.remove(database, "-10", "10")
    if reason == "edit":
        bot.groups.edit(td.UpdateMessageContent(chat_id=-10, message_id=10, new_content=telegram().content))
    if reason == "lost":
        bot.app.getChat = AsyncMock(return_value=td.Error(code=403, message="denied"))
    assert not await morning.review(bot.groups)
    assert not await morning.review(bot.groups)
    answer.assert_not_awaited()


async def test_metadata_only_fetch_after_explicit_entry(enabled, bot, database, telegram, monkeypatch):
    await sleep_and_receive(bot, telegram, age=7*3600)
    with database:
        database.execute("UPDATE group_inbox SET received=received-7*3600")
    msg = address(telegram, 10, 7*3600)
    msg.date = database.execute("SELECT sent FROM group_missed").fetchone()[0]
    bot.app.getMessage.return_value = msg
    state.set_state(state.SleepState.AWAKE)

    async def accept(messages, tools, usage):
        assert not inbox.message(database, enabled.key, "10")
        bot.app.getMessage.assert_not_called()
        alias = json.loads(messages[-1]["content"])["chat_alias"]
        return {"tool_calls": [{"type": "function", "function": {"name": "enter_dialog",
                                "arguments": json.dumps({"chat_alias": alias, "note": "intent"})}}]}

    monkeypatch.setattr(models, "complete", accept)
    assert await morning.review(bot.groups)
    assert focus.active().anchor_id == "10"
    bot.app.getMessage.assert_awaited_once()
    assert not await morning.review(bot.groups)
    bot.app.sendMessage.assert_not_called()
    bot.app.viewMessages.assert_not_called()

async def test_cancelled_morning_is_present_in_turn_journal(enabled, bot, database, telegram, monkeypatch):
    from Mila_observatory.api.group_pipeline import group_turns

    await sleep_and_receive(bot, telegram)
    state.set_state(state.SleepState.AWAKE)
    started, hold = asyncio.Event(), asyncio.Event()

    async def blocked(*args, **kwargs):
        started.set()
        await hold.wait()

    monkeypatch.setattr(models, "complete", blocked)
    task = asyncio.create_task(morning.review(bot.groups))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    turn, = group_turns()
    assert turn["group"]["kind"] == "notification" and turn["group"]["outcome"] == "cancelled"
    assert not turn["success"] and "synthetic-marker" not in str(turn)
    assert not database.execute("SELECT 1 FROM group_missed").fetchone()
    assert not await morning.review(bot.groups)
    bot.app.sendMessage.assert_not_called()


async def test_failed_morning_is_present_in_turn_journal(enabled, bot, database, telegram, monkeypatch):
    from core.pipeline import ThinkPipeline
    from Mila_observatory.api.group_pipeline import group_turns

    await sleep_and_receive(bot, telegram)
    state.set_state(state.SleepState.AWAKE)
    monkeypatch.setattr(ThinkPipeline, "group_notification", AsyncMock(side_effect=RuntimeError("secret-canary")))
    with pytest.raises(RuntimeError):
        await morning.review(bot.groups)
    turn, = group_turns()
    assert turn["group"]["outcome"] == "internal_error"
    assert not turn["success"] and "secret-canary" not in str(turn)
    assert not database.execute("SELECT 1 FROM group_missed").fetchone()
    assert not await morning.review(bot.groups)
