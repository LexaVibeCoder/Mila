"""Ordinary model/tool and Telegram events, using local synthetic participants only."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core import contact_boundary as boundary, db, delivery, pipeline as pipeline_module
from core.delivery import TurnContext
from core.events import Notification
from core.pipeline import ThinkPipeline
from core.queue import MessageCoordinate
from core.tools.executor import ToolExecutor


@pytest.fixture
def peer(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "synthetic.db"))
    db.init_db()
    db.ensure_user_exists("101", "Anna")
    db.ensure_chat_exists("101", "Anna")
    return "101"


@pytest.mark.parametrize("phrase", ["не пиши мне", "Мила, пожалуйста, не надо больше писать мне", "больше не пиши",
                                    "Больше мне не пиши", "Не пиши мне больше никогда"])
def test_clear_requests(phrase):
    assert boundary.do_not_contact(phrase)


@pytest.mark.parametrize("phrase", ["Ты слишком навязчивая", "я ему сказал: не пиши мне",
                                    "Не пиши мне код, объясни словами", "@боря, не пиши мне",
                                    "Если я скажу «не пиши мне», ты поймёшь?",
                                    "Больше мне не пиши это слово", "Не пиши мне больше, чем нужно"])
def test_not_a_contact_ban(phrase):
    assert not boundary.do_not_contact(phrase)


async def test_private_receipt_stop_resume_and_replay(peer, monkeypatch, tmp_path):
    from core import queue
    from core.context import buffer
    from core.memory.indexer import MemoryIndexer
    monkeypatch.setattr(buffer, "CONTEXT_DB_PATH", str(tmp_path / "context.db"))
    indexer = MemoryIndexer.__new__(MemoryIndexer)
    indexer._schedule = lambda coro: coro.close()
    coord = MessageCoordinate(SimpleNamespace(indexer=indexer))
    # Real queue entry, archive and boundary; no media, indexing or generation.
    monkeypatch.setattr(coord, "_worker", AsyncMock())
    msg = SimpleNamespace(sender_id=SimpleNamespace(user_id=101), date=1776000000)
    async def accept(text, mid, **flags):
        note = Notification("text", peer, peer, text=text, message_id=mid)
        monkeypatch.setattr(queue, "normalize_event", AsyncMock(return_value=note))
        await coord.handle(None, SimpleNamespace(**(vars(msg) | flags)))

    await accept("Не пиши мне", 3, forward_info=object())
    await accept("Не пиши мне", 4, sender_id=SimpleNamespace(user_id=102))
    assert not boundary.stopped(peer)
    await accept("Мила, пожалуйста, не пиши мне", 10)
    await accept("Привет", 11)
    await accept("Можно снова мне писать", 9)
    assert boundary.stopped(peer)
    assert not db.get_available_chats()
    executor = ToolExecutor(None, None, peer, peer)
    assert (await executor.execute_action({"action_type": "enter_dialog",
            "params": {"chat_alias": "anna", "note": "reason"}}))["status"] == "error"
    await accept("Можешь снова мне писать", 12)
    await accept("Не пиши мне", 10)
    assert not boundary.stopped(peer)
    assert [row["chat_id"] for row in db.get_available_chats()] == [peer]
    for task in coord._tasks.values():
        await task


@pytest.mark.parametrize("reason", ["disabled", "revoked", "bad_schema", "stale"])
async def test_private_dispatch_denied_before_effect(peer, monkeypatch, reason):
    from Mila_observatory.runtime import runtime_config
    flags = {"send_message": reason != "disabled"}
    original_get = runtime_config.get
    monkeypatch.setattr(runtime_config, "get", lambda key, default=None:
                        flags if key == "tools" else original_get(key, default))
    presence = {"state": "rest", "focus_chat_id": None, "generation": 2}
    turn = TurnContext("dry-turn", peer, peer, dict(presence), incoming_notification=True)
    calls = []
    async def generate(**kw):
        import json
        calls.append(kw)
        if len(calls) > 1:
            return {"thoughts": "", "tool_calls": [], "finish_reason": "stop"}
        if reason == "revoked":
            flags["send_message"] = False
        if reason == "stale":
            presence["generation"] += 1
        args = {"chat_alias": "anna", "text": "test"}
        if reason == "bad_schema":
            args["unknown"] = True
        func = SimpleNamespace(name="send_message", arguments=json.dumps(args))
        return {"thoughts": "", "tool_calls": [SimpleNamespace(id="t", function=func)],
                "finish_reason": "tool_calls"}
    monkeypatch.setattr(pipeline_module, "_get_presence_state", lambda: dict(presence))
    monkeypatch.setattr(pipeline_module, "build_main_llm_system_prompt", lambda *a, **k: "s")
    monkeypatch.setattr(ThinkPipeline, "main_llm", property(lambda _: SimpleNamespace(
        generate=generate, default_temperature=.1)))
    pipeline = ThinkPipeline(None, None, peer, peer)
    dispatch = AsyncMock(side_effect=AssertionError("not permitted"))
    monkeypatch.setattr(pipeline, "_execute_single_action", dispatch)
    events = [e async for e in pipeline._run_stream("hello", [], None, turn=turn)]
    dispatch.assert_not_awaited()
    assert not any(e["kind"] in {"reply_bubbles", "reply_tool"} for e in events)
    if reason == "stale":
        assert events[-1]["reason"] == "stale focus"
    else:
        assert any(e.get("action", {}).get("status") == "error" for e in events)


async def test_unadvertised_or_rebound_recipient(peer):
    executor = ToolExecutor(None, None, peer, peer)
    for alias, granted in [("101", {"anna": peer}), ("anna", {}), ("anna", {"anna": "102"})]:
        action = {"action_type": "send_message", "_notification_target": peer, "_offered_targets": granted,
                  "params": {"chat_alias": alias, "text": "hello"}}
        assert (await executor.execute_action(action))["status"] == "error"


@pytest.mark.parametrize("change", ["stop", "withdraw", "remove", "manual_block", "sleep"])
async def test_delivery_rechecks_after_typing(peer, monkeypatch, change):
    from core.tools import executor
    from contextlib import closing
    allow = [True]
    monkeypatch.setattr(executor, "note_allowed", lambda: allow[0])
    send = AsyncMock()
    monkeypatch.setattr(delivery, "send_text", send)
    monkeypatch.setattr(delivery, "send_typing", AsyncMock())
    async def delay(_):
        if change == "stop":
            boundary.record(peer, 12, True)
        elif change == "withdraw":
            allow[0] = False
        elif change == "remove":
            with closing(db.get_conn()) as conn, conn:
                conn.execute("DELETE FROM chats WHERE chat_id=?", (peer,))
        elif change == "manual_block":
            with closing(db.get_conn()) as conn, conn:
                conn.execute("UPDATE users SET relationship_type='blocked' WHERE user_id=?", (peer,))
        elif change == "sleep":
            with closing(db.get_conn()) as conn, conn:
                conn.execute("CREATE TABLE IF NOT EXISTS sleep_state(id INTEGER PRIMARY KEY,state TEXT)")
                conn.execute("INSERT OR REPLACE INTO sleep_state (id,state) VALUES(1,'sleeping')")
    monkeypatch.setattr(delivery.asyncio, "sleep", delay)
    indexer = Mock()
    result = await delivery.deliver_messages(client=None, target=peer, bubbles=["hello"],
        my_user_id="1", indexer=indexer, via="send_message_brush_off")
    assert not result.ok and result.sent == 0
    send.assert_not_awaited()
    indexer.add_chunk.assert_not_called()


async def test_tdlib_retry_checks_contact_before_second_attempt(peer, monkeypatch):
    from pytdbot import types
    client = SimpleNamespace(sendTextMessage=AsyncMock(side_effect=[
        types.Error(code=429, message="retry after 1"), SimpleNamespace(id=42),
    ]))
    monkeypatch.setattr(delivery, "send_typing", AsyncMock())
    waits = []
    async def clock(_):
        waits.append(True)
        if len(waits) == 2:  # typing delay, then retry backoff
            boundary.record(peer, 11, True)
    monkeypatch.setattr(delivery.asyncio, "sleep", clock)
    indexer = Mock()
    result = await delivery.deliver_messages(client=client, target=peer, bubbles=["hello"],
        my_user_id="1", indexer=indexer, via="send_message_brush_off")
    assert result.sent == 0 and not result.ok
    assert client.sendTextMessage.await_count == 1
    indexer.add_chunk.assert_not_called()


async def test_manual_block_not_low_sentiment_controls_initiative_and_tools(peer):
    from contextlib import closing
    from core.contact_boundary import permitted
    from core.groups.attention import awake
    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE users SET sentiment=-0.9 WHERE user_id=?", (peer,))
    assert awake() and permitted(peer) and db.get_available_chats()
    executor = ToolExecutor(None, None, peer, peer)
    msg = {"action_type": "send_message", "_notification_target": peer,
           "params": {"chat_alias": "anna", "text": "ordinary note"}}
    assert (await executor.execute_action(msg))["status"] == "ready"
    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE users SET relationship_type='blocked' WHERE user_id=?", (peer,))
    boundary.record(peer, 50, False)  # opt-in cannot undo an owner-pinned block
    assert not permitted(peer) and not db.get_available_chats()
    assert (await executor.execute_action(msg))["status"] == "error"
    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE users SET relationship_type='auto' WHERE user_id=?", (peer,))
    assert permitted(peer)
