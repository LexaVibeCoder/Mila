"""Chat mutes affect notification routing while keeping conversation history."""

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import db
from core.delivery import TurnContext
from core.pipeline import ThinkPipeline
from core.presence import enter_dialog, enter_working, get_presence
from core.tools.executor import ToolExecutor, get_tool_definitions
from Mila_observatory.runtime import runtime_config


@pytest.fixture
def executor(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "mila.db"))
    db.init_db()
    db.ensure_chat_exists("10001", "Alpha")
    db.ensure_chat_exists("10002", "Beta")
    return ToolExecutor(None, None, "user-1", "10001")


async def _call(executor, tool, **params):
    return await executor.execute_action({"action_type": tool, "params": params,
        **({"_notification_target": executor.chat_id} if tool == "send_message" else {})})


def test_mute_tool_is_offered_only_when_awake_and_enabled(monkeypatch):
    def exposed(state):
        return any(t["function"]["name"] == "mute_chat" for t in get_tool_definitions(state))

    assert all(exposed(state) for state in ("rest", "working", "dialog"))
    assert not exposed("sleep")
    monkeypatch.setattr(runtime_config, "get", lambda key, default=None: {"mute_chat": False})
    assert not exposed("rest")


@pytest.mark.parametrize("state", ["rest", "working", "dialog"])
async def test_muting_another_chat_preserves_presence(executor, state):
    if state == "working":
        enter_working("alpha task")
    elif state == "dialog":
        enter_dialog("10001", "Alpha")
    initial = get_presence()

    result = await _call(executor, "mute_chat", chat_alias="beta", duration_minutes=30)

    assert result["status"] == "muted"
    assert db.get_chat_mute_until("10002") == datetime.fromisoformat(result["muted_until"]).timestamp()
    assert db.get_chat_mute_until("10001") is None
    assert get_presence() == initial


@pytest.mark.parametrize("params", [
    {}, {"duration_minutes": 5}, {"chat_alias": "unknown", "duration_minutes": 5},
    {"chat_alias": "alpha", "duration_minutes": 0}, {"chat_alias": "alpha", "duration_minutes": True},
    {"chat_alias": "alpha", "duration_minutes": 1.5},
    {"chat_alias": "alpha", "duration_minutes": 10**20},
])
async def test_invalid_mute_preserves_focus(executor, params):
    enter_dialog("10001", "Alpha")
    assert (await _call(executor, "mute_chat", **params))["status"] == "error"
    assert get_presence()["focus_chat_id"] == "10001"
    assert db.get_chat_mute_until("10001") is None


async def test_sandbox_mute_is_ignored(executor):
    sandbox = ToolExecutor(None, None, "user-1", "10001", sandbox=True)
    assert (await _call(sandbox, "mute_chat", chat_alias="alpha", duration_minutes=5))["status"] == "ignored"
    assert db.get_chat_mute_until("10001") is None


async def test_muted_chat_becomes_available_at_expiry(executor, monkeypatch):
    db.add_chunk("10002", "user-2", "beta message")
    db.add_chunk("10001", "user-1", "alpha message")
    latest = db.get_global_last_activity()
    await _call(executor, "mute_chat", chat_alias="alpha", duration_minutes=30)
    extended = await _call(executor, "mute_chat", chat_alias="alpha", duration_minutes=60)
    deadline = datetime.fromisoformat(extended["muted_until"]).timestamp()

    assert [chat["alias"] for chat in db.get_available_chats()] == ["beta"]
    assert [chat["chat_id"] for chat in db.get_chats_by_last_activity(limit=1)] == ["10002"]
    assert db.get_global_last_activity() == db.get_recent_chunks("10002")[0]["time_start"]
    assert (await _call(executor, "enter_dialog", chat_alias="alpha", note="alpha reason"))["status"] == "error"
    assert (await _call(executor, "send_message", text="alpha reply"))["status"] == "error"
    assert (await _call(executor, "peek_recent_chats", chat_aliases=["alpha"]))["status"] == "error"

    monkeypatch.setattr(db, "time", SimpleNamespace(time=lambda: deadline))
    assert db.get_chat_mute_until("10001") is None
    assert db.get_global_last_activity() == latest
    assert (await _call(executor, "enter_dialog", chat_alias="alpha", note="alpha reason"))["status"] == "switched"
    assert (await _call(executor, "send_message", text="alpha reply"))["status"] == "ready"
    assert db.get_recent_chunks("10001")[0]["content"] == "alpha message"


@pytest.mark.parametrize(("target", "notification_chat"), [
    ("alpha", "10002"), ("beta", "10002"), ("beta", "10001"),
])
async def test_pipeline_uses_focus_to_decide_whether_to_leave_dialog(
    executor, monkeypatch, target, notification_chat,
):
    enter_dialog("10001", "Alpha")
    turn = TurnContext("turn-1", notification_chat, "user-1", get_presence())
    tool_call = SimpleNamespace(id="call-1", function=SimpleNamespace(
        name="mute_chat", arguments=json.dumps({"chat_alias": target, "duration_minutes": 5, "note": "alpha reason"}),
    ))
    generate = AsyncMock(side_effect=[
        {"thoughts": "draft", "tool_calls": [tool_call]},
        {"thoughts": "alpha reply", "tool_calls": []},
    ])
    monkeypatch.setattr(ThinkPipeline, "main_llm", property(lambda _: SimpleNamespace(
        generate=generate, default_temperature=0.7,
    )))
    monkeypatch.setattr("core.pipeline.build_main_llm_system_prompt", lambda *args, **kwargs: "system")
    pipeline = ThinkPipeline(None, None, "user-1", notification_chat)
    from core.delivery import DeliveryResult
    prelude = AsyncMock(return_value=DeliveryResult(True,'10001',1))
    events = [event async for event in pipeline._run_stream("alpha", [], None, turn=turn,deliver_prelude=prelude)]
    if notification_chat=='10001':
        prelude.assert_awaited_once_with(['draft'],'10001')
    else:
        prelude.assert_not_awaited()
    result, = [event["action"] for event in events if event["kind"] == "action"]
    assert result["status"] == "muted"
    if target == "alpha":
        assert events[-1] == {"kind": "silence", "reason": "chat muted"}
        assert get_presence()["state"] == turn.mode == "rest"
        assert get_presence()["focus_chat_id"] is None
        assert turn.resolve_target() is None
        assert "Я закончила разговор и отдыхаю" in result["journal_event"]
        assert "alpha reason" not in result["journal_event"]
        generate.assert_awaited_once()
    elif notification_chat == "10001":
        assert events[-1] == {"kind": "reply_bubbles", "texts": ["alpha reply"]}
        assert get_presence()["focus_chat_id"] == turn.resolve_target() == "10001"
        assert "Beta: beta" not in generate.await_args.kwargs["system_prompt"]
    else:
        assert events[-1] == {"kind": "silence", "reason": "chat muted"}
        assert get_presence()["focus_chat_id"] == turn.resolve_target() == "10001"
