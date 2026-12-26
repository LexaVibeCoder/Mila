"""One group speech act, addressed only through labels from the current display."""
import json
from unittest.mock import AsyncMock

import pytest
from pytdbot import types as td

from core import delivery
from core.groups import context, focus, inbox, models


def reply(ref, **extra):
    args = {"message_ref": ref, "text": "line", **extra}
    return {"tool_calls": [{"type": "function", "function": {
        "name": "reply_in_group", "arguments": json.dumps(args)}}]}


@pytest.fixture
def reading(invitation, bot, database, monkeypatch, telegram):
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    monkeypatch.setattr(delivery.random, "uniform", lambda *_: 0)
    bot.app.sendChatAction = AsyncMock(return_value=td.Ok())

    async def send(**params):
        parent = params.get("reply_to")
        return telegram(8, sender_id=td.MessageSenderUser(user_id=42), is_outgoing=True,
                        reply_to=td.MessageReplyToMessage(chat_id=-10, message_id=parent.message_id)
                        if parent else None)
    bot.app.sendMessage = AsyncMock(side_effect=send)
    return context.build(database, visit, visit.entry_seq, bot.me)


@pytest.mark.parametrize("answers, target", [
    ([{"content": "line"}], "all"), ([reply("m1")], "native"),
    ([reply("m9"), reply("m1")], "native"),
    ([reply("m9"), reply("m9")], None), ([reply("m9"), {"content": "unsafe"}], None),
    ([reply(7)], None), ([reply("m1", user_id="101")], None),
    ([{"tool_calls": [{"type": "function", "function": {"name": "send_message", "arguments": "{}"}}]}], None),
    # content next to a single tool is tolerated and ignored
    ([{**reply("m1"), "content": "unsafe"}], "native"),
])
async def test_speech_and_unknown_ref(reading, bot, monkeypatch, answers, target):
    request = AsyncMock(side_effect=answers)
    monkeypatch.setattr(models, "complete", request)
    assert await bot.groups.dialog.step() == 0
    assert request.await_count == len(answers)
    tools = request.await_args_list[0].args[1]
    if len(answers) == 2:
        assert [t["function"]["name"] for t in request.await_args.args[1]] == ["reply_in_group"]
    assert [t["function"]["name"] for t in tools] == ["reply_in_group", "enter_rest", "mute_chat", "search_memory"]
    assert tools[0]["function"]["parameters"]["properties"]["message_ref"]["enum"] == ["m1"]
    if not target:
        bot.app.sendMessage.assert_not_called()
        return
    bot.app.sendMessage.assert_awaited_once()
    params = bot.app.sendMessage.await_args.kwargs
    assert params["chat_id"] == -10 and params["topic_id"].forum_topic_id == 3
    if target == "native":
        assert params["reply_to"].message_id == 7
    else:
        assert params["reply_to"] is None


async def test_vanished_parent_is_terminal(reading, bot, database, invitation):
    turn = delivery.TurnContext.for_group(reading, invitation.route)
    turn.allow("201")
    assert turn.resolve_target() is None
    plan = turn.group_plan("reply_in_group", {"message_ref": "m1", "text": "line"})
    assert not turn.group_plan("plain_text", {"text": "fallback"})
    with database:
        inbox.remove(database, "-10", "7")
    assert await delivery.deliver_group(bot.groups, plan) == "cancelled"
    bot.app.sendMessage.assert_not_called()


async def test_revoked_tool(reading, bot, invitation, runtime):
    turn = delivery.TurnContext.for_group(reading, invitation.route)
    runtime.set("tools.send_message", False)
    assert "reply_in_group" not in str(bot.groups.dialog.tools(reading))
    assert not turn.group_plan("plain_text", {"text": "line"})


@pytest.mark.parametrize("output", [
    {"content": '{"at":"01.01 00:01","by":"Мила","ref":"m1","text":"line","new":true}'},
    {"content": 'prefix ```json\n{"message_ref": "m1", "text": "line"}\n```'},
    {"content": "u0123456789, line"},
    {"content": "(молчу)"},
    {"content": "(пусто)"},
    {"content": " [Молчание] "},
    {"content": "*не отвечаю*"},
    {"content": "prefix <|no_reply|>"},
    reply("m1", text="(тишина)"),
    reply("m1", text='{"to":"m1","text":"line"}'),
    reply("m1", text="group_0123456789ab"),
])
async def test_history_echo_is_never_delivered(reading, bot, monkeypatch, database, output):
    monkeypatch.setattr(models, "complete", AsyncMock(return_value=output))
    await bot.groups.dialog.step()
    bot.app.sendChatAction.assert_not_called()
    bot.app.sendMessage.assert_not_called()
    assert database.execute("SELECT 1 FROM group_log WHERE reason='unsafe_format'").fetchone()


async def test_real_reply_about_silence_is_not_a_marker(reading, bot, monkeypatch):
    message = {"content": "Название «Тишина» подходит для этой песни."}
    monkeypatch.setattr(models, "complete", AsyncMock(return_value=message))
    await bot.groups.dialog.step()
    bot.app.sendMessage.assert_awaited_once()
