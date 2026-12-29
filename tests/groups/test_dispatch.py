"""One-shot group choices cannot write ordinary replies into another conversation."""
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from core.groups import dispatch, models
from core.groups.queue import focus_snapshot
from core.llm.persona import load_prompt
from core.tools.executor import notification_tools, single_action


def action(name, **args):
    return {"type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


@pytest.mark.parametrize("reply, expected", [
    ({"content": None}, "silence"), ({"content": "alpha"}, "plain_text"),
    ({"tool_calls": [action("enter_dialog", chat_alias="test", note="intent")]}, "enter_dialog"),
    ({"tool_calls": [action("send_message", chat_alias="test", text="note")]}, "send_message"),
    ({"tool_calls": [action("send_message", chat_alias="other", text="note")]}, "wrong_target"),
    ({"tool_calls": [action("enter_dialog", chat_alias="test", topic_id=7)]}, "invalid_arguments"),
    ({"tool_calls": [action("search_memory")]}, "forbidden_tool"),
    ({"tool_calls": [action("enter_dialog"), action("send_message")]}, "conflicting_actions"),
    # content next to a single tool is tolerated and ignored
    ({"tool_calls": [action("send_message", chat_alias="test", text="note")], "content": "line"}, "send_message"),
    ({"tool_calls": [action("enter_dialog", chat_alias="test", note="intent")], "content": "  "}, "enter_dialog"),
    ({}, "invalid_response"),
])
def test_one_tool(runtime, reply, expected):
    assert single_action(reply, notification_tools("test", writable=True))[0] == expected


def test_preview_counts_only_visible_incoming_messages(invitation, bot, database):
    from core import db
    from core.events import GroupEvent
    from core.groups import inbox

    db.ensure_user_exists("303", "hidden")
    key = invitation.event.key
    with database:
        database.execute("UPDATE users SET relationship_type='blocked' WHERE user_id='303'")
        inbox.accept(database, GroupEvent(key, "8", "303", 124, "hidden", parent_id="7"))
        inbox.accept(database, GroupEvent(key, "9", "42", 125, "outgoing", author_kind="self", outgoing=True))
        inbox.accept(database, GroupEvent(key, "10", "101", 126, "service", service=True))
        inbox.accept(database, GroupEvent(key, "11", "202", 127, "unrelated"))
        inbox.accept(database, GroupEvent(key, "12", "101", 128, "update"))
    notice = bot.groups.notices.take()
    _, packet = dispatch.preview(bot.groups, notice, {})
    assert packet["new_count"] == 3
    assert [row["text"] for row in packet["lines"]] == ["line-7", "update"]


@pytest.mark.parametrize("base,model,with_tools,stops", [
    ("https://openrouter.ai/api/v1", "deepseek/test", True, True),
    ("https://openrouter.ai/api/v1", "deepseek/test", False, False),
    ("https://openrouter.ai/api/v1", "other/test", True, False),
    ("https://openrouter.ai.test/v1", "deepseek/test", True, False),
])
async def test_empty_response_transport_is_scoped(runtime, monkeypatch, base, model, with_tools, stops):
    from config import settings

    monkeypatch.setattr(settings, "LLM_API_KEY", "synthetic")
    runtime.set("llm.api_base", base)
    runtime.set("llm.model", model)
    messages = [{"role": "system", "content": "task"}, {"role": "user", "content": "event"}]
    tools = notification_tools("example", writable=True) if with_tools else []

    def respond(request):
        body = json.loads(request.content)
        assert ("stop" in body) == stops
        assert (models.QUIET_STOP in body["messages"][0]["content"]) == stops
        if stops:
            assert body["stop"] == [models.QUIET_STOP]
        assert body["messages"][-1] == messages[-1]
        return httpx.Response(200, json={"choices": [{"message": {"content": ""}, "finish_reason": "stop"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        message = await models.complete(messages, tools, Mock(), client=http)
    assert single_action(message, tools) == ("silence", {})
    assert messages[0]["content"] == "task"
    assert single_action({"content": models.QUIET_STOP}, tools)[0] == "plain_text"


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
        assert messages[0]["content"].count(load_prompt("persona/shared")) == 1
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
        return {"tool_calls": [action("enter_dialog", chat_alias=alias, note="intent")]}

    monkeypatch.setattr(models, "complete", answer)
    assert await dispatch.dispatch(bot.groups)
    assert bot.groups.record.call_args.args[-1] == "forbidden_tool"
    bot.groups.enter.assert_not_called()
