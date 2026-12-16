"""One single-use, unsplit delivery plan for the conversation of the invitation."""
import json
from unittest.mock import AsyncMock

from core import delivery
from core.groups import dispatch, models
from core.groups.queue import focus_snapshot


async def test_exact_address_no_continuation(invitation, bot, monkeypatch):
    note = "line-1\n\nline-2"
    before = focus_snapshot()
    gateway = AsyncMock(return_value="confirmed")
    monkeypatch.setattr(delivery, "deliver_group", gateway)
    private = AsyncMock()
    monkeypatch.setattr(delivery, "deliver_messages", private)

    async def answer(messages, tools, usage):
        alias = json.loads(messages[-1]["content"])["chat_alias"]
        args = json.dumps({"chat_alias": alias, "text": note})
        return {"tool_calls": [{"type": "function", "function": {"name": "send_message", "arguments": args}}]}

    request = AsyncMock(side_effect=answer)
    monkeypatch.setattr(models, "complete", request)
    assert await dispatch.dispatch(bot.groups)
    request.assert_awaited_once()
    gateway.assert_awaited_once()
    plan = gateway.await_args.args[1]
    assert plan.key.ids == ("-10", "3") and plan.parts == (note,)
    assert plan.via == "send_message_brush_off" and plan.focus == before
    assert focus_snapshot() == before and not bot.groups.notices.take()
    private.assert_not_called()


async def test_once_even_if_gateway_fails(invitation, bot, monkeypatch):
    gateway = AsyncMock(return_value="failed")
    monkeypatch.setattr(delivery, "deliver_group", gateway)
    notice = bot.groups.notices.take()
    args = {"chat_alias": notice.alias, "text": "line"}
    for other in ({"chat_alias": "other"}, {"topic_id": "4"}, {"text": " "}):
        assert await bot.groups.brush_off(notice, {**args, **other}) == "grant_denied"
    assert await bot.groups.brush_off(notice, args) == "failed"
    assert await bot.groups.brush_off(notice, args) == "grant_denied"
    gateway.assert_awaited_once()


async def test_no_alias_or_protocol_echo_in_note(invitation, bot, monkeypatch):
    bot.app.sendChatAction = AsyncMock()
    bot.app.sendMessage = AsyncMock()

    async def echo(messages, tools, usage):
        alias = json.loads(messages[-1]["content"])["chat_alias"]
        args = json.dumps({"chat_alias": alias, "text": f"{alias}, line"})
        return {"tool_calls": [{"type": "function", "function": {"name": "send_message", "arguments": args}}]}

    monkeypatch.setattr(models, "complete", echo)
    assert await dispatch.dispatch(bot.groups)
    bot.app.sendChatAction.assert_not_called()
    bot.app.sendMessage.assert_not_called()
