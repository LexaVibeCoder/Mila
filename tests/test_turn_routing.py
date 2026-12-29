"""Replies follow the global dialog focus, not the notification sender."""

import asyncio
import json
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pytdbot import types

import core.db as db
import core.delivery as delivery
import core.pipeline as pipeline_module
import core.proactive as proactive
import core.queue as queue_module
from core.delivery import TurnContext, deliver_messages
from core.pipeline import ThinkPipeline
from core.queue import MessageCoordinate
from core.tg_adapter import notify_pipeline_error
from core.tools.executor import ToolExecutor


DIALOG_A = {
    "state": "dialog",
    "focus_chat_id": "10001",
    "focus_user_name": "A",
    "note": "",
    "updated_at": "2026-01-01T00:00:00+00:00",
}


@pytest.fixture(autouse=True)
def routing_database(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "mila.db"))
    db.init_db()
    for peer, name in (("10001", "Alpha"), ("20002", "Beta"), ("30003", "Gamma")):
        db.ensure_chat_exists(peer, name)


class _FakeLLM:
    default_temperature = 0.7

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    async def generate(self, **kwargs):
        self.calls.append(kwargs)
        return self._responses.pop(0)


def _reply(text):
    return {"thoughts": text, "tool_calls": None, "finish_reason": "stop",
            "reasoning": ""}


async def _run(pipeline, turn, user="user-2", chat="20002"):
    return [event async for event in pipeline._run_stream(
        "hi", [], None, request_user_id=user, request_chat_id=chat,
        turn=turn)]


@pytest.mark.asyncio
async def test_dialog_turn_replies_to_focus_not_notification_sender(monkeypatch):
    fake = _FakeLLM([_reply("hello")])
    monkeypatch.setattr(ThinkPipeline, "main_llm", property(lambda self: fake))
    monkeypatch.setattr(pipeline_module, "_max_iterations", lambda: 3)
    monkeypatch.setattr(pipeline_module, "build_main_llm_system_prompt",
                        lambda *a, **k: "system")
    pipeline = ThinkPipeline(None, None, "user-2", "20002")
    monkeypatch.setattr(pipeline, "_attach_media", lambda m, media, default_chat_id=None: m)
    monkeypatch.setattr(pipeline, "_build_notification_block", lambda *a, **k: None)

    turn = TurnContext(turn_id="turn-1", chat_id="20002", user_id="user-2",
                       presence=DIALOG_A)

    events = await _run(pipeline, turn)

    # The event itself has no destination...
    assert events[-1] == {"kind": "reply_bubbles", "texts": ["hello"]}
    assert turn.resolve_target() == "10001"
    assert turn.resolve_target("20002") is None


@pytest.mark.asyncio
async def test_presence_snapshot_is_not_reread_mid_turn(monkeypatch):
    read_calls = []

    def fake_presence():
        read_calls.append(1)
        return {"state": "rest", "focus_chat_id": None, "updated_at": None}

    prompts = []
    fake = _FakeLLM([_reply("hello")])
    monkeypatch.setattr(ThinkPipeline, "main_llm", property(lambda self: fake))
    monkeypatch.setattr(pipeline_module, "_max_iterations", lambda: 3)
    monkeypatch.setattr(pipeline_module, "_get_presence_state", fake_presence)
    monkeypatch.setattr(pipeline_module, "build_main_llm_system_prompt",
                        lambda *a, **k: prompts.append(k.get("presence")) or "system")
    pipeline = ThinkPipeline(None, None, "user-2", "20002")
    monkeypatch.setattr(pipeline, "_attach_media", lambda m, media, default_chat_id=None: m)
    monkeypatch.setattr(pipeline, "_build_notification_block", lambda *a, **k: None)

    turn = TurnContext(turn_id="turn-1", chat_id="20002", user_id="user-2",
                       presence=DIALOG_A)
    await _run(pipeline, turn)

    # No global presence reads: the snapshot drives prompt/tools.
    assert read_calls == []
    assert prompts and prompts[0]["state"] == "dialog"
    assert prompts[0]["focus_chat_id"] == "10001"
    assert turn.resolve_target() == "10001"


def test_resolve_target_fails_closed_for_foreign_chat():
    turn = TurnContext(turn_id="turn-1", chat_id="20002", user_id="user-2",
                       presence=DIALOG_A)

    assert turn.resolve_target() == "10001"
    assert turn.resolve_target("20002") is None
    assert turn.resolve_target("30003") is None

    turn.allow("20002")
    assert turn.resolve_target() == "20002"
    assert turn.resolve_target("30003") is None


def test_pseudo_owner_has_no_target_without_grant():
    turn = TurnContext(turn_id="turn-1", chat_id="proactive", user_id="proactive",
                       presence={"state": "rest"})

    assert turn.resolve_target() is None
    turn.allow("20002")
    assert turn.resolve_target() == "20002"


@pytest.mark.asyncio
async def test_proactive_turn_uses_open_dialog_snapshot(monkeypatch):
    fake = _FakeLLM([_reply("hello")])
    monkeypatch.setattr(ThinkPipeline, "main_llm", property(lambda self: fake))
    monkeypatch.setattr(pipeline_module, "_max_iterations", lambda: 3)
    monkeypatch.setattr(pipeline_module, "build_main_llm_system_prompt",
                        lambda *a, **k: "system")
    pipeline = ThinkPipeline(None, None, "proactive", "proactive")
    monkeypatch.setattr(pipeline, "_attach_media", lambda m, media, default_chat_id=None: m)
    monkeypatch.setattr(pipeline, "_build_notification_block", lambda *a, **k: None)

    turn = TurnContext(turn_id="turn-1", chat_id="proactive", user_id="proactive",
                       presence=DIALOG_A, proactive=True)

    events = await _run(pipeline, turn, user="proactive", chat="proactive")

    assert events[-1] == {"kind": "reply_bubbles", "texts": ["hello"]}
    assert turn.resolve_target() == "10001"
    assert turn.resolve_target("20002") is None


@pytest.mark.asyncio
async def test_delivery_records_only_to_target(monkeypatch):
    sent = []
    recorded = []

    async def fake_send_text(client, chat_id, text, **kwargs):
        sent.append((str(chat_id), text))

    async def fake_send_typing(client, chat_id):
        return None

    class _Indexer:
        def add_chunk(self, chat_id, user_id, content, **kwargs):
            recorded.append(("chunk", chat_id))
            return "chunk-1"

    monkeypatch.setattr(delivery, "send_text", fake_send_text)
    monkeypatch.setattr(delivery, "send_typing", fake_send_typing)
    monkeypatch.setattr(delivery.random, "uniform", lambda a, b: 0)
    monkeypatch.setattr(delivery, "push_message",
                        lambda chat_id, content, **kwargs: recorded.append(("ctx", chat_id)))

    result = await deliver_messages(client=None, target="20002", bubbles=["hello"],
                                    my_user_id="me", indexer=_Indexer())

    assert result.ok and result.sent == 1
    assert sent == [("20002", "hello")]
    assert recorded == [("chunk", "20002"), ("ctx", "20002")]


class _FakePipeline:
    def __init__(self):
        self.user_id = "system"
        self.chat_id = "system"
        self.calls = []

    async def process_message_stream(self, **kwargs):
        self.calls.append(kwargs)
        yield {"type": "reply", "texts": ["hello from B"], "via": "bubbles"}


class _FakeBot:
    def __init__(self):
        self.me = SimpleNamespace(id=42)
        self.pipeline = _FakePipeline()
        self.indexer = SimpleNamespace(
            add_chunk=lambda chat_id, user_id, **kw: f"chunk-{chat_id}")
        self.sent = []
        self.recorded = []

    def _build_histories(self, chat_id):
        return [], []

    def _resolve_roles_in_histories(self, history, chat_id):
        return history

    async def _compress_context(self, chat_id):
        return None


def _saved_messages_client():
    return SimpleNamespace(
        createPrivateChat=AsyncMock(return_value=SimpleNamespace(
            id=42, type=types.ChatTypePrivate(user_id=42),
        )),
        sendTextMessage=AsyncMock(return_value=SimpleNamespace(id=1)),
    )


async def test_reactive_failure_alert_goes_only_to_saved_messages(monkeypatch):
    bot = _FakeBot()
    bot.indexer.add_chunk = Mock()
    client = _saved_messages_client()
    error = "LLM authorization failed (HTTP 403)"
    monkeypatch.setattr(queue_module, "get_presence", lambda: dict(DIALOG_A))
    monkeypatch.setattr(queue_module, "get_user_info", lambda user_id: {})
    monkeypatch.setattr(queue_module, "get_needs_tracker", lambda: SimpleNamespace(
        get_needs=lambda **kwargs: {"current_hour": 12, "fatigue": 0.0},
    ))
    monkeypatch.setattr("core.sleep.manager.is_sleeping", lambda: False)

    async def stream(**kwargs):
        yield {"type": "error", "error": error}

    bot.pipeline.process_message_stream = stream
    coordinator = MessageCoordinate(bot)
    coordinator._events["20002"] = asyncio.Event()
    coordinator._pending["20002"] = ["alpha message"]

    await coordinator._generate_for_chat(client, "20002")

    bot.indexer.add_chunk.assert_not_called()
    client.createPrivateChat.assert_awaited_once_with(user_id=bot.me.id, force=True)
    client.sendTextMessage.assert_awaited_once_with(
        chat_id=42, text=f"Ошибка пайплайна Mila\n{error}",
        disable_web_page_preview=True,
    )


async def test_reactive_mute_discards_pending_notifications_for_target_chat(monkeypatch):
    db.ensure_chat_exists("10001", "Alpha")
    db.ensure_chat_exists("20002", "Beta")
    bot = _FakeBot()
    coordinator = MessageCoordinate(bot)
    coordinator._events["10001"] = asyncio.Event()
    target_event = coordinator._events["20002"] = asyncio.Event()
    target_event.set()
    coordinator._pending["10001"] = [(1, "alpha")]
    coordinator._pending["20002"] = [(2, "beta")]
    coordinator._batch_media["20002"] = {"fresh_ids": ["chunk-1"]}
    monkeypatch.setattr(queue_module, "get_needs_tracker", lambda: SimpleNamespace(
        get_needs=lambda **kwargs: {"current_hour": 12, "fatigue": 0.0},
    ))
    monkeypatch.setattr("core.sleep.manager.is_sleeping", lambda: False)

    async def stream(**kwargs):
        executor = ToolExecutor(None, None, "user-1", "10001")
        action = await executor.execute_action({
            "action_type": "mute_chat", "params": {"chat_alias": "beta", "duration_minutes": 1},
        })
        yield {"type": "action", "action": action}
        with closing(db.get_conn()) as conn, conn:
            conn.execute("UPDATE chat_mutes SET muted_until=0 WHERE chat_id='20002'")
        yield {"type": "silence"}

    bot.pipeline.process_message_stream = stream
    assert await coordinator._generate_for_chat(None, "10001") is False
    assert db.get_chat_mute_until("20002") is None
    assert "20002" not in coordinator._pending
    assert "20002" not in coordinator._batch_media
    assert not target_event.is_set()


async def test_proactive_iteration_limit_alert_survives_focus_change(monkeypatch):
    bot = _FakeBot()
    bot.app = _saved_messages_client()
    error = "Pipeline iteration limit reached (3)"
    result = {"success": False, "error": error, "error_code": "iteration_limit"}
    current = dict(DIALOG_A)
    monkeypatch.setattr("core.db.get_chats_by_last_activity", lambda **kwargs: [{"chat_id": "10001"}])
    monkeypatch.setattr("core.presence.get_presence", lambda: dict(current))
    monkeypatch.setattr(proactive, "build_proactive_block", lambda _: "alpha prompt")

    async def stream(**kwargs):
        current["focus_chat_id"] = "30003"
        yield {"type": "error", "error": error, "result": result}

    bot.pipeline.process_message_stream = stream

    assert await proactive.run_proactive_turn(bot) == result
    bot.app.sendTextMessage.assert_awaited_once_with(
        chat_id=42, text=f"Ошибка пайплайна Mila\n{error}",
        disable_web_page_preview=True,
    )


async def test_proactive_log_includes_llm_iterations_and_delivery(monkeypatch, tmp_path):
    bot = _FakeBot()
    bot.app = None
    bot.pipeline = ThinkPipeline(None, None, "system", "system")
    fake = _FakeLLM([_reply("alpha reply")])
    monkeypatch.setattr(ThinkPipeline, "main_llm", property(lambda self: fake))
    monkeypatch.setattr(pipeline_module, "build_main_llm_system_prompt", lambda *a, **k: "alpha system")
    monkeypatch.setattr(pipeline_module, "get_needs_tracker",
                        lambda: SimpleNamespace(apply_action_effect=lambda _: None))
    monkeypatch.setattr(pipeline_module.settings, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr("core.db.get_chats_by_last_activity", lambda **kwargs: [{"chat_id": "10001"}])
    monkeypatch.setattr("core.presence.get_presence", lambda: dict(DIALOG_A))
    monkeypatch.setattr("core.sleep.manager.is_sleeping", lambda: False)
    monkeypatch.setattr(proactive, "build_proactive_block", lambda _: "alpha trigger")
    monkeypatch.setattr(proactive, "_record_last_run", lambda _: None)
    monkeypatch.setattr(proactive, "deliver_messages", AsyncMock(
        return_value=delivery.DeliveryResult(False, "10001", 1, "interrupted"),
    ))

    await proactive._handle_action(bot, "write_to_user", {"write_to_user": 0.8}, 1300,
                                   {"fatigue": 0.25})

    path, = tmp_path.glob("pipeline_*.json")
    log = json.loads(path.read_text())
    assert log["chat_id"] == "proactive"
    assert log["trigger"] == {"kind": "proactive", "text": "alpha trigger"}
    assert log["llm_iterations"][0]["response"]["thoughts"] == "alpha reply"
    assert log["proactive"]["idle_seconds"] == 1300
    assert log["proactive"]["probabilities"] == {"write_to_user": 0.8}
    assert log["proactive"]["delivery"] == {
        "target": "10001", "sent": 1, "ok": False, "error": "interrupted",
    }
    assert log["success"] is False


async def test_proactive_wait_is_logged_without_llm(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline_module.settings, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(proactive, "_record_last_run", lambda _: None)

    await proactive._handle_action(None, "wait", {"wait": 1.0}, 1300, {"fatigue": 0.25})

    path, = tmp_path.glob("pipeline_*.json")
    log = json.loads(path.read_text())
    assert log["success"] is True
    assert log["llm_iterations"] == []
    assert log["proactive"]["action"] == "wait"
    assert log["proactive"]["needs"] == {"fatigue": 0.25}


async def test_error_alert_rejects_chat_of_another_user(caplog):
    client = _saved_messages_client()
    client.createPrivateChat.return_value.type = types.ChatTypePrivate(user_id=43)

    await notify_pipeline_error(client, 42, "alpha failure")

    client.sendTextMessage.assert_not_awaited()
    assert "Pipeline alert to Saved Messages failed" in caplog.text


@pytest.mark.asyncio
async def test_queue_turn_sends_to_presence_focus(monkeypatch):
    bot = _FakeBot()
    monkeypatch.setattr(queue_module, "get_presence", lambda: dict(DIALOG_A))
    monkeypatch.setattr(queue_module, "get_user_info", lambda user_id: {})
    monkeypatch.setattr(queue_module, "get_needs_tracker", lambda: SimpleNamespace(
        get_needs=lambda chat_id=None: {"current_hour": 12, "fatigue": 0.0},
        apply_action_effect=lambda *a: None,
    ))
    monkeypatch.setattr("core.sleep.manager.is_sleeping", lambda: False)

    async def fake_send_text(client, chat_id, text, **kwargs):
        bot.sent.append((str(chat_id), text))

    async def fake_send_typing(client, chat_id):
        return None

    monkeypatch.setattr(delivery, "send_text", fake_send_text)
    monkeypatch.setattr(delivery, "send_typing", fake_send_typing)
    monkeypatch.setattr(delivery.random, "uniform", lambda a, b: 0)
    monkeypatch.setattr(delivery, "push_message",
                        lambda chat_id, content, **kwargs: bot.recorded.append(chat_id))

    coordinator = MessageCoordinate(bot)
    coordinator._events["20002"] = asyncio.Event()
    coordinator._pending["20002"] = ["hello"]
    coordinator._chat_user["20002"] = "user-2"

    await coordinator._generate_for_chat(client=None, chat_id="20002")

    assert bot.sent == [("10001", "hello from B")]
    assert bot.recorded == ["10001"]
    turn = bot.pipeline.calls[0]["turn"]
    assert turn.chat_id == "20002"
    assert turn.presence["focus_chat_id"] == "10001"


@pytest.mark.asyncio
@pytest.mark.parametrize(("incoming", "should_interrupt"), [
    ("10001", True),   # current dialog
    ("20002", True),   # source of the notification
    ("30003", False),  # unrelated chat
])
async def test_queue_interrupts_only_focus_or_notification(monkeypatch, incoming, should_interrupt):
    bot = _FakeBot()
    entered, release = asyncio.Event(), asyncio.Event()

    async def stream(**kwargs):
        entered.set()
        await release.wait()
        yield {"type": "reply", "texts": ["response"], "via": "bubbles"}

    bot.pipeline.process_message_stream = stream
    monkeypatch.setattr(queue_module, "get_presence", lambda: dict(DIALOG_A))
    monkeypatch.setattr(queue_module, "get_user_info", lambda user_id: {})
    monkeypatch.setattr(queue_module, "get_needs_tracker", lambda: SimpleNamespace(
        get_needs=lambda chat_id=None: {"current_hour": 12, "fatigue": 0.0},
        apply_action_effect=lambda *a: None))
    monkeypatch.setattr("core.sleep.manager.is_sleeping", lambda: False)

    async def send(client, chat_id, text, **kwargs):
        bot.sent.append((str(chat_id), text))

    async def typing(client, chat_id):
        pass

    monkeypatch.setattr(delivery, "send_text", send)
    monkeypatch.setattr(delivery, "send_typing", typing)
    monkeypatch.setattr(delivery.random, "uniform", lambda *a: 0)
    monkeypatch.setattr(delivery, "push_message", lambda *a, **k: None)
    coordinator = MessageCoordinate(bot)
    coordinator._events["20002"] = asyncio.Event()
    coordinator._pending["20002"] = ["initial notification"]
    coordinator._chat_user["20002"] = "user-2"
    coordinator._batch_media["20002"] = {"image_data_urls": ["synthetic-image"]}
    task = asyncio.create_task(coordinator._generate_for_chat(None, "20002"))
    await entered.wait()
    coordinator._revisions[incoming] = 1
    if incoming == "20002":
        coordinator._pending["20002"].append("additional notification")
        coordinator._events["20002"].set()
    release.set()
    assert await task is should_interrupt
    if should_interrupt:
        assert not bot.sent
        assert coordinator._pending["20002"][0] == "initial notification"
        assert coordinator._batch_media["20002"]["image_data_urls"] == ["synthetic-image"]
        if incoming == "20002":
            assert coordinator._pending["20002"] == ["initial notification", "additional notification"]
    else:
        assert bot.sent == [("10001", "response")]


@pytest.mark.asyncio
async def test_workers_serialize_turns_without_blocking_incoming(monkeypatch):
    bot = _FakeBot()
    bot.indexer.add_chunk = Mock()
    first_started, release = asyncio.Event(), asyncio.Event()
    started = []

    async def stream(**kwargs):
        started.append(kwargs["request_chat_id"])
        if len(started) == 1:
            first_started.set()
            await release.wait()
        yield {"type": "silence", "reason": "test"}

    bot.pipeline.process_message_stream = stream
    monkeypatch.setattr(queue_module, "get_presence", lambda: dict(DIALOG_A))
    monkeypatch.setattr(queue_module, "get_user_info", lambda user_id: {})
    monkeypatch.setattr(queue_module, "get_needs_tracker", lambda: SimpleNamespace(
        get_needs=lambda chat_id=None: {"current_hour": 12, "fatigue": 0.0},
        apply_action_effect=lambda *a: None))
    monkeypatch.setattr("core.sleep.manager.is_sleeping", lambda: False)
    monkeypatch.setattr(queue_module.settings, "ENABLE_TYPING_WAIT", False)
    coordinator = MessageCoordinate(bot)
    for chat in ("10001", "20002"):
        coordinator._events[chat] = asyncio.Event()
        coordinator._pending[chat] = ["message"]
        coordinator._chat_user[chat] = "user"
    first = asyncio.create_task(coordinator._worker(None, "10001"))
    await first_started.wait()
    second = asyncio.create_task(coordinator._worker(None, "20002"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert started == ["10001"]
    assert coordinator._pending["20002"] == ["message"]
    release.set()
    await asyncio.gather(first, second)
    assert started == ["10001", "20002"]
    assert [call.kwargs["kind"] for call in bot.indexer.add_chunk.call_args_list] == ["silence", "silence"]


@pytest.mark.asyncio
async def test_external_presence_change_blocks_stale_reply(monkeypatch):
    bot = _FakeBot()
    entered, release = asyncio.Event(), asyncio.Event()
    presence = dict(DIALOG_A)

    async def stream(**kwargs):
        entered.set()
        await release.wait()
        yield {"type": "reply", "texts": ["response"], "via": "bubbles"}

    bot.pipeline.process_message_stream = stream
    monkeypatch.setattr(queue_module, "get_presence", lambda: dict(presence))
    monkeypatch.setattr(queue_module, "get_user_info", lambda user_id: {})
    monkeypatch.setattr(queue_module, "get_needs_tracker", lambda: SimpleNamespace(
        get_needs=lambda chat_id=None: {"current_hour": 12, "fatigue": 0.0},
        apply_action_effect=lambda *a: None))
    monkeypatch.setattr("core.sleep.manager.is_sleeping", lambda: False)
    coordinator = MessageCoordinate(bot)
    coordinator._events["10001"] = asyncio.Event()
    coordinator._pending["10001"] = ["message"]
    task = asyncio.create_task(coordinator._generate_for_chat(None, "10001"))
    await entered.wait()
    presence.update(state="dialog", focus_chat_id="20002", updated_at="new")
    release.set()
    assert await task is True
    assert coordinator._pending["10001"] == ["message"]
    assert bot.sent == []


@pytest.mark.asyncio
async def test_presence_change_during_typing_delay_blocks_first_bubble(monkeypatch):
    bot = _FakeBot()
    presence = dict(DIALOG_A)
    monkeypatch.setattr(queue_module, "get_presence", lambda: dict(presence))
    monkeypatch.setattr(queue_module, "get_user_info", lambda user_id: {})
    monkeypatch.setattr(queue_module, "get_needs_tracker", lambda: SimpleNamespace(
        get_needs=lambda chat_id=None: {"current_hour": 12, "fatigue": 0.0},
        apply_action_effect=lambda *a: None))
    monkeypatch.setattr("core.sleep.manager.is_sleeping", lambda: False)

    async def typing(client, chat_id):
        presence.update(focus_chat_id="20002", updated_at="new")

    async def send(client, chat_id, text, **kwargs):
        bot.sent.append(text)

    monkeypatch.setattr(delivery, "send_typing", typing)
    monkeypatch.setattr(delivery, "send_text", send)
    monkeypatch.setattr(delivery.random, "uniform", lambda *a: 0)
    coordinator = MessageCoordinate(bot)
    coordinator._events["10001"] = asyncio.Event()
    coordinator._pending["10001"] = ["message"]
    assert await coordinator._generate_for_chat(None, "10001") is True
    assert bot.sent == []
    assert coordinator._pending["10001"] == ["message"]


@pytest.mark.parametrize("typing_chat", ["20002", "10001"])
async def test_typing_budget_ends_for_sender_and_focus(monkeypatch, typing_chat):
    bot = _FakeBot()
    bot.indexer.add_chunk = Mock()
    completed = []

    async def stream(**kwargs):
        yield {"type": "silence", "reason": "test"}
        completed.append(kwargs["user_message"])

    bot.pipeline.process_message_stream = stream
    monkeypatch.setattr(queue_module, "get_presence", lambda: dict(DIALOG_A))
    monkeypatch.setattr(queue_module, "get_user_info", lambda user_id: {})
    monkeypatch.setattr(queue_module, "get_needs_tracker", lambda: SimpleNamespace(
        get_needs=lambda **kw: {"current_hour": 12, "fatigue": 0.0},
        apply_action_effect=lambda *a: None))
    monkeypatch.setattr("core.sleep.manager.is_sleeping", lambda: False)
    monkeypatch.setattr(queue_module.settings, "ENABLE_TYPING_WAIT", True)
    monkeypatch.setattr(queue_module.settings, "TYPING_WAIT_MAX_SECONDS", 0.02)
    monkeypatch.setattr(queue_module.settings, "TYPING_POLL_INTERVAL", 0.005)
    coordinator = MessageCoordinate(bot)
    coordinator._events["20002"] = asyncio.Event()
    coordinator._pending["20002"] = ["alpha"]
    monkeypatch.setattr(coordinator, "is_user_typing", lambda chat: chat == typing_chat)
    await asyncio.wait_for(coordinator._worker(None, "20002"), 1)
    assert completed == ["alpha"]


async def test_one_shot_uncertain_ack_does_not_restore_drained_notification(monkeypatch):
    from core.presence import enter_rest
    enter_rest()
    bot = _FakeBot()
    coordinator = MessageCoordinate(bot)
    event=coordinator._events["20002"]=asyncio.Event()
    coordinator._pending["20002"]=[(1,"old notification")]
    monkeypatch.setattr(queue_module,"get_needs_tracker",lambda:SimpleNamespace(get_needs=lambda **kw:{"current_hour":12,"fatigue":0.0}))
    monkeypatch.setattr("core.sleep.manager.is_sleeping",lambda:False)
    async def stream(**kw):
        kw["turn"].allow("20002")
        yield {"type":"reply","texts":["note"],"via":"send_message_brush_off"}
    bot.pipeline.process_message_stream=stream
    async def ambiguous(**kwargs):
        coordinator._pending["20002"].append((2,"new notification"))
        event.set()
        return delivery.DeliveryResult(False,"20002",0,"confirmation timeout",consumed=True)
    monkeypatch.setattr(queue_module,"deliver_messages",ambiguous)
    assert await coordinator._generate_for_chat(None,"20002")
    assert coordinator._pending["20002"]==[(2,"new notification")]
