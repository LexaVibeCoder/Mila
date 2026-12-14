"""One-shot group choices cannot write ordinary replies into another conversation."""
import json
from unittest.mock import AsyncMock, Mock

import pytest

from core.groups import dispatch, models
from core.groups.queue import focus_snapshot
from core.tools.executor import notification_tools, single_action


def action(name, **args):
    return {"type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


@pytest.mark.parametrize("reply, expected", [
    ({"content": None}, "silence"), ({"content": "alpha"}, "plain_text"),
    ({"tool_calls": [action("enter_dialog", chat_alias="test")]}, "enter_dialog"),
    ({"tool_calls": [action("send_message", chat_alias="test", text="note")]}, "send_message"),
    ({"tool_calls": [action("send_message", chat_alias="other", text="note")]}, "wrong_target"),
    ({"tool_calls": [action("enter_dialog", chat_alias="test", topic_id=7)]}, "invalid_arguments"),
    ({"tool_calls": [action("search_memory")]}, "forbidden_tool"),
    ({"tool_calls": [action("enter_dialog"), action("send_message")]}, "conflicting_actions"),
    ({"tool_calls": [action("send_message")], "content": "line"}, "conflicting_actions"),
    ({}, "invalid_response"),
])
def test_one_tool(runtime, reply, expected):
    assert single_action(reply, notification_tools("test", writable=True))[0] == expected


@pytest.mark.parametrize("reply, reason", [
    ({"content": ""}, "silence"), ({"content": "line"}, "plain_text"),
    ({"tool_calls": [action("enter_dialog"), action("send_message")]}, "conflicting_actions"),
    (TimeoutError(), "timeout"),
])
async def test_isolated_turn(invitation, bot, monkeypatch, database, reply, reason):
    before = focus_snapshot()
    bot.groups.record = Mock()
    bot.groups.enter = bot.groups.brush_off = AsyncMock()
    bot.pipeline = Mock(user_id="secret-peer", chat_id="secret-chat")

    async def answer(messages, tools, usage):
        assert not bot.messages.turn_lock.locked()
        assert "secret-" not in str(messages)
        assert [x["role"] for x in messages] == ["system", "user"]
        data = json.loads(messages[-1]["content"])
        assert data["lines"][0]["text"] == "line-7"
        assert set(data["occupation"]) == {"fatigue", "time", "state"}
        assert {t["function"]["name"] for t in tools} == {"enter_dialog", "send_message"}
        if isinstance(reply, Exception):
            raise reply
        usage({"prompt_tokens": 23})
        return reply

    monkeypatch.setattr(models, "complete", answer)
    assert await dispatch.dispatch(bot.groups)
    assert bot.groups.record.call_args.args[-1] == reason
    assert focus_snapshot() == before
    bot.groups.enter.assert_not_called()
    assert not bot.groups.notices.take()
    assert not database.execute("SELECT 1 FROM chunks").fetchone()
    if reason != "timeout":
        assert database.execute("SELECT input_tokens FROM group_calls").fetchone()[0] == 23


async def test_permission_lost_during_generation(invitation, bot, monkeypatch, runtime):
    bot.groups.record = Mock()
    bot.groups.enter = AsyncMock()

    async def answer(messages, tools, usage):
        runtime.set("tools.presence", False)
        alias = json.loads(messages[-1]["content"])["chat_alias"]
        return {"tool_calls": [action("enter_dialog", chat_alias=alias)]}

    monkeypatch.setattr(models, "complete", answer)
    assert await dispatch.dispatch(bot.groups)
    assert bot.groups.record.call_args.args[-1] == "forbidden_tool"
    bot.groups.enter.assert_not_called()
