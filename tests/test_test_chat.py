"""Observatory test chat: sandbox rules, session identity and test diary."""

from types import SimpleNamespace

import pytest

import core.pipeline as pipeline_module
from core.delivery import TurnContext
from core.pipeline import ThinkPipeline
from core.test_chat import store
from core.test_chat.context import SandboxContext
from core.tools.executor import ToolExecutor, get_tool_definitions


def _context(session: dict) -> SandboxContext:
    return SandboxContext(
        session_id=session["session_id"],
        chat_id=session["chat_id"],
        alias=session["alias"],
        user_name=session["user_name"],
        user_id=session["user_id"],
        state=session["state"],
    )


def _executor(session: dict, sandbox: bool = True) -> ToolExecutor:
    return ToolExecutor(
        text_memory=None,
        embedding_client=None,
        current_user_id=session["user_id"],
        chat_id=session["chat_id"],
        sandbox=sandbox,
        sandbox_context=_context(session),
    )


def test_dialog_tools_stay_normal_in_sandbox():
    names = [d["function"]["name"] for d in get_tool_definitions("dialog")]
    assert "search_memory" in names
    assert "write_diary" in names
    assert "update_diary" in names
    assert "enter_dialog" in names
    assert "send_message" not in names
    assert "send_message" in [d["function"]["name"] for d in get_tool_definitions("rest", notification_alias="alpha")]
    assert "start_sleep" in names


def test_session_identity_is_derived_from_name():
    session = store.create_session(title="scenario", user_name="Алекс")
    sid = session["session_id"]
    assert session["user_name"] == "Алекс"
    assert session["user_id"] == "test-user:алекс"
    assert session["alias"] == "алекс"
    assert session["state"] == "dialog"

    updated = store.update_session(sid, user_name="Мария Петрова", state="rest")
    assert updated["user_name"] == "Мария Петрова"
    assert updated["user_id"] == "test-user:мария-петрова"
    assert updated["alias"] == "мария-петрова"
    assert updated["state"] == "rest"

    store.delete_session(sid)


def test_store_diary_roundtrip_and_session_delete():
    session = store.create_session(user_name="Алекс")
    sid = session["session_id"]

    first = store.add_diary_entry(sid, "alpha event", "day_entries")
    second = store.add_diary_entry(sid, "beta feeling", "reflection_entries")
    assert first and second
    assert store.get_diary_context(sid).count("[ID:") == 2

    assert store.update_diary_entry(sid, first["id"], "alpha updated") is True
    entries = store.get_diary_entries(sid)
    assert entries[0]["content"] == "alpha updated"

    assert store.delete_diary_entry(sid, second["id"]) is True
    assert len(store.get_diary_entries(sid)) == 1

    assert store.delete_session(sid) is True
    assert store.get_diary_entries(sid) == []


@pytest.mark.asyncio
async def test_sandbox_diary_writes_only_session_diary(monkeypatch):
    import core.diary.manager as real_diary

    monkeypatch.setattr(real_diary, "add_diary_entry",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("real diary")))
    monkeypatch.setattr(real_diary, "update_diary_entry",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("real diary")))

    session = store.create_session(user_name="Алекс")
    sid = session["session_id"]
    executor = _executor(session)

    written = await executor.execute_action({
        "action_type": "write_diary",
        "params": {"entry": "alpha event", "category": "day_entries"},
    })
    assert written["status"] == "written"
    entries = store.get_diary_entries(sid)
    assert len(entries) == 1
    assert entries[0]["content"] == "alpha event"

    updated = await executor.execute_action({
        "action_type": "update_diary",
        "params": {"entry": "alpha updated", "entry_id": str(entries[0]["id"])},
    })
    assert updated["status"] == "updated"
    assert store.get_diary_entries(sid)[0]["content"] == "alpha updated"

    store.delete_session(sid)


@pytest.mark.asyncio
async def test_sandbox_without_context_never_touches_real_state(monkeypatch):
    import core.diary.manager as real_diary
    import core.presence as real_presence

    monkeypatch.setattr(real_diary, "add_diary_entry",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("real diary")))
    monkeypatch.setattr(real_diary, "update_diary_entry",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("real diary")))
    monkeypatch.setattr(real_presence, "enter_rest",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("real presence")))

    executor = ToolExecutor(
        text_memory=None, embedding_client=None,
        current_user_id="test-user:алекс", chat_id="990000000001",
        sandbox=True,
    )
    for action in (
        {"action_type": "write_diary", "params": {"entry": "alpha"}},
        {"action_type": "update_diary", "params": {"entry": "alpha", "entry_id": "1"}},
        {"action_type": "enter_rest", "params": {}},
        {"action_type": "send_message", "params": {"text": "hello"}},
    ):
        result = await executor.execute_action(action)
        assert result["status"] == "ignored", action


@pytest.mark.asyncio
async def test_sandbox_presence_switches_session_state_only():
    session = store.create_session(user_name="Алекс")
    sid = session["session_id"]
    ctx = _context(session)
    executor = ToolExecutor(
        text_memory=None, embedding_client=None,
        current_user_id=session["user_id"], chat_id=session["chat_id"],
        sandbox=True, sandbox_context=ctx,
    )

    rest = await executor.execute_action({"action_type": "enter_rest", "params": {}})
    assert rest["status"] == "switched"
    assert rest["presence"]["state"] == "rest"
    assert store.get_session(sid)["state"] == "rest"
    assert ctx.state == "rest"

    dialog = await executor.execute_action({
        "action_type": "enter_dialog",
        "params": {"chat_alias": session["alias"], "note": "хочу поговорить"},
    })
    assert dialog["status"] == "switched"
    assert dialog["presence"]["focus_chat_id"] == session["chat_id"]
    assert dialog["presence"]["chat_alias"] == session["alias"]
    assert store.get_session(sid)["state"] == "dialog"

    # A real/unknown chat does not exist here: silently ignored, state kept.
    ignored = await executor.execute_action({
        "action_type": "enter_dialog",
        "params": {"chat_alias": "real-chat", "note": "x"},
    })
    assert ignored["status"] == "ignored"
    assert store.get_session(sid)["state"] == "dialog"

    store.delete_session(sid)


@pytest.mark.asyncio
async def test_sandbox_send_message_and_unused_tools():
    session = store.create_session(user_name="Алекс", state="rest")
    sid = session["session_id"]
    executor = _executor(session)

    own = await executor.execute_action({
        "action_type": "send_message", "_notification_target": session["chat_id"],
        "params": {"text": "hello", "chat_alias": session["alias"]},
    })
    assert own == {"type": "send_message", "text": "hello",
                   "chat_id": session["chat_id"], "status": "ready"}

    default = await executor.execute_action({
        "action_type": "send_message", "_notification_target": session["chat_id"], "params": {"text": "hello"},
    })
    assert default["status"] == "ready"

    foreign = await executor.execute_action({
        "action_type": "send_message", "_notification_target": session["chat_id"],
        "params": {"text": "hello", "chat_alias": "real-chat"},
    })
    assert foreign["status"] == "ignored"

    for action in ("start_sleep", "peek_recent_chats", "mystery_tool"):
        result = await executor.execute_action(
            {"action_type": action, "params": {}})
        assert result["status"] == "ignored", action

    store.delete_session(sid)


@pytest.mark.asyncio
async def test_sandbox_search_hides_legacy_null_user_rows(monkeypatch):
    import core.db as db

    monkeypatch.setattr(
        db, "search_memories_like",
        lambda user_id, query, limit=5, *, shared=False: (
            [] if not shared else
            [{"mem_id": "mem-1", "content": "legacy fact", "user_id": None}]
        ),
    )

    sandbox = ToolExecutor(
        text_memory=None, embedding_client=None,
        current_user_id=store.user_id_for_name("Алекс"),
        chat_id="990000000001", sandbox=True,
    )
    result = sandbox._sqlite_fallback("legacy", "test")
    assert result["results"] == []

    normal = ToolExecutor(
        text_memory=None, embedding_client=None,
        current_user_id="user-1", chat_id="chat-1", sandbox=False,
    )
    result = normal._sqlite_fallback("legacy", "test")
    assert result["results"][0]["content"] == "legacy fact"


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


def _tool_call(name, arguments):
    return SimpleNamespace(
        id=f"call-{name}",
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def _sandbox_snapshot() -> dict:
    return {
        "state": "dialog",
        "focus_chat_id": "990000000001",
        "focus_user_name": "Алекс",
        "focus_chat_alias": "алекс",
        "chat_alias": "алекс",
        "note": "",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }


@pytest.mark.asyncio
async def test_sandbox_turn_skips_log_needs_and_global_presence(monkeypatch):
    fake = _FakeLLM([_reply("hello")])
    monkeypatch.setattr(ThinkPipeline, "main_llm", property(lambda self: fake))
    monkeypatch.setattr(pipeline_module, "_max_iterations", lambda: 3)

    captured = {}

    def fake_prompt(*args, **kwargs):
        captured.update(kwargs)
        return "system"

    monkeypatch.setattr(pipeline_module, "build_main_llm_system_prompt", fake_prompt)

    # Any global presence read means the turn escaped its session snapshot.
    monkeypatch.setattr(pipeline_module, "_get_presence_state",
                        lambda: (_ for _ in ()).throw(AssertionError("global presence read")))

    pipeline = ThinkPipeline(None, None, "test-user:алекс", "990000000001")
    monkeypatch.setattr(pipeline, "_attach_media",
                        lambda messages, media, default_chat_id=None: messages)

    log_calls = []
    monkeypatch.setattr(pipeline, "_save_log",
                        lambda *a, **k: log_calls.append(a) or _noop())

    needs_calls = []
    monkeypatch.setattr(pipeline_module, "get_needs_tracker", lambda: SimpleNamespace(
        apply_action_effect=lambda action: needs_calls.append(action)))

    turn = TurnContext(
        turn_id="turn-test",
        chat_id="990000000001",
        user_id="test-user:алекс",
        presence=_sandbox_snapshot(),
    )
    ctx = SandboxContext(
        session_id="session-1", chat_id="990000000001", alias="алекс",
        user_name="Алекс", user_id="test-user:алекс", state="dialog",
    )

    result = await pipeline.process_message(
        user_message="hi",
        user_visible_history=[],
        agent_internal_history=[{"role": "user", "content": "alpha"}] * 15,
        request_user_id="test-user:алекс",
        request_chat_id="990000000001",
        turn=turn,
        sandbox=True,
        sandbox_context=ctx,
        sandbox_diary_context="[ID: 1] alpha",
    )

    assert result["success"] is True
    assert result["reply_texts"] == ["hello"]
    assert captured.get("diary_context_override") == "[ID: 1] alpha"
    assert captured["session_incoming_count"] == 15
    assert "sandbox_mode" not in captured
    assert log_calls == []
    assert needs_calls == []
    # Real dialog tools stay available (unused ones are ignored by the executor).
    tool_names = [t["function"]["name"] for t in fake.calls[0]["tools"]]
    assert "search_memory" in tool_names
    assert "write_diary" in tool_names
    assert "enter_rest" in tool_names


@pytest.mark.asyncio
async def test_runner_stores_user_and_reply_rows(monkeypatch):
    from core.test_chat import runner

    session = store.create_session(user_name="Алекс")
    sid = session["session_id"]

    fake = _FakeLLM([_reply("hello")])
    monkeypatch.setattr(ThinkPipeline, "main_llm", property(lambda self: fake))
    monkeypatch.setattr(pipeline_module, "_max_iterations", lambda: 3)
    monkeypatch.setattr(pipeline_module, "build_main_llm_system_prompt",
                        lambda *a, **k: "system")
    monkeypatch.setattr(ThinkPipeline, "_attach_media",
                        staticmethod(lambda messages, media, default_chat_id=None: messages))

    result = await runner.run_turn(sid, "hello")

    assert [m["role"] for m in result["messages"]] == ["user", "assistant"]
    assert result["messages"][0]["content"] == "hello"
    assert result["messages"][1]["kind"] == "bubble"
    assert result["messages"][1]["content"] == "hello"
    assert result["session"]["user_name"] == "Алекс"

    history = store.build_history(sid)
    assert [m["role"] for m in history] == ["user", "assistant"]

    assert store.delete_session(sid) is True
    assert store.get_messages(sid) == []


@pytest.mark.asyncio
async def test_runner_write_diary_tool_uses_session_diary(monkeypatch):
    from core.test_chat import runner

    session = store.create_session(user_name="Алекс")
    sid = session["session_id"]

    fake = _FakeLLM([
        {"thoughts": "", "tool_calls": [
            _tool_call("write_diary",
                       '{"entry": "alpha event", "category": "day_entries"}'),
        ], "finish_reason": "tool_calls", "reasoning": ""},
        _reply("записала"),
    ])
    monkeypatch.setattr(ThinkPipeline, "main_llm", property(lambda self: fake))
    monkeypatch.setattr(pipeline_module, "_max_iterations", lambda: 3)
    monkeypatch.setattr(pipeline_module, "build_main_llm_system_prompt",
                        lambda *a, **k: "system")
    monkeypatch.setattr(ThinkPipeline, "_attach_media",
                        staticmethod(lambda messages, media, default_chat_id=None: messages))

    result = await runner.run_turn(sid, "запиши это")

    assert result["messages"][1]["content"] == "записала"
    entries = store.get_diary_entries(sid)
    assert len(entries) == 1
    assert entries[0]["content"] == "alpha event"

    store.delete_session(sid)


@pytest.mark.asyncio
async def test_runner_rest_to_dialog_tool_switch_persists(monkeypatch):
    from core.test_chat import runner

    session = store.create_session(user_name="Алекс", state="rest")
    sid = session["session_id"]

    fake = _FakeLLM([
        {"thoughts": "", "tool_calls": [
            _tool_call("enter_dialog",
                       '{"chat_alias": "%s", "note": "хочу поговорить"}'
                       % session["alias"]),
        ], "finish_reason": "tool_calls", "reasoning": ""},
        _reply("привет"),
    ])
    monkeypatch.setattr(ThinkPipeline, "main_llm", property(lambda self: fake))
    monkeypatch.setattr(pipeline_module, "_max_iterations", lambda: 3)
    monkeypatch.setattr(pipeline_module, "build_main_llm_system_prompt",
                        lambda *a, **k: "system")
    monkeypatch.setattr(ThinkPipeline, "_attach_media",
                        staticmethod(lambda messages, media, default_chat_id=None: messages))

    result = await runner.run_turn(sid, "привет")

    assert result["session"]["state"] == "dialog"
    assert store.get_session(sid)["state"] == "dialog"
    assert result["messages"][-1]["content"] == "привет"

    store.delete_session(sid)


@pytest.mark.asyncio
async def test_api_session_lifecycle():
    from fastapi import HTTPException
    from Mila_observatory.api import test_chat as api
    from Mila_observatory.models import (
        TestChatDiaryRequest,
        TestChatDiaryUpdateRequest,
        TestChatSessionCreateRequest,
        TestChatSessionUpdateRequest,
    )

    meta = await api.test_chat_meta()
    assert meta.default_user_name == store.DEFAULT_USER_NAME
    assert meta.states == list(store.VALID_STATES)

    created = await api.create_test_session(
        TestChatSessionCreateRequest(title="api scenario", user_name="Алекс"))
    sid = created.session_id
    assert created.user_name == "Алекс"
    assert created.user_id == "test-user:алекс"

    updated = await api.update_test_session(
        sid, TestChatSessionUpdateRequest(user_name="Мария", state="rest"))
    assert updated.user_name == "Мария"
    assert updated.state == "rest"
    assert updated.user_id == "test-user:мария"

    detail = await api.get_test_session(sid)
    assert detail.session.session_id == sid
    assert detail.messages == []

    entry = await api.create_test_diary_entry(
        sid, TestChatDiaryRequest(content="alpha event"))
    assert entry.content == "alpha event"
    updated_entry = await api.update_test_diary_entry(
        sid, entry.id, TestChatDiaryUpdateRequest(content="alpha updated"))
    assert updated_entry.content == "alpha updated"
    assert len(await api.list_test_diary(sid)) == 1
    assert (await api.delete_test_diary_entry(sid, entry.id))["success"] is True

    assert (await api.delete_test_session(sid))["success"] is True
    with pytest.raises(HTTPException) as exc:
        await api.get_test_session(sid)
    assert exc.value.status_code == 404


async def _noop():
    return None


@pytest.mark.parametrize("operation", ["clear", "delete"])
async def test_history_removal_waits_for_running_turn(monkeypatch, operation):
    import asyncio
    from core.test_chat import runner
    from Mila_observatory.api import test_chat as api

    sid = store.create_session(user_name="user-1")["session_id"]
    started, release = asyncio.Event(), asyncio.Event()

    async def generate(self, **kwargs):
        started.set()
        await release.wait()
        return {"success": True, "reply_texts": ["alpha reply"]}

    monkeypatch.setattr(ThinkPipeline, "process_message", generate)
    turn = asyncio.create_task(runner.run_turn(sid, "alpha message"))
    await asyncio.wait_for(started.wait(), 2)
    remove = api.clear_test_session if operation == "clear" else api.delete_test_session
    removal = asyncio.create_task(remove(sid))
    await asyncio.sleep(0)
    try:
        assert not removal.done()
        assert [r["role"] for r in store.get_messages(sid)] == ["user"]
    finally:
        release.set()
        result, response = await asyncio.wait_for(asyncio.gather(turn, removal), 2)
    assert [r["role"] for r in result["messages"]] == ["user", "assistant"]
    assert response["success"]
    assert store.get_messages(sid) == []
    assert bool(store.get_session(sid)) == (operation == "clear")


async def test_reopened_chat_pages_back_without_gaps_after_new_arrivals():
    from Mila_observatory.api import test_chat as api

    sid = store.create_session(user_name="user-1")["session_id"]
    conn = store._connect()
    try:
        conn.executemany(
            "INSERT INTO test_chat_messages(session_id, role, content, created_at) "
            "VALUES (?, 'user', ?, '2026-01-01')",
            [(sid, str(i)) for i in range(1001)],
        )
        conn.commit()
    finally:
        conn.close()

    page = await api.get_test_session(sid)
    assert len(page.messages) == 100
    assert page.messages[-1].content == "1000"
    store.append_message(sid, "user", "new arrival")
    complete = list(page.messages)
    while page.has_earlier:
        page = await api.get_test_session(sid, before_id=page.messages[0].id)
        complete = page.messages + complete
    assert [m.content for m in complete] == [str(i) for i in range(1001)]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["dialog", "rest", "working"])
async def test_observatory_turn_never_imports_live_context(state, sleep_env, monkeypatch, capsys):
    import json
    from core import action_journal, db
    from core.llm import persona
    from Mila_observatory.api import test_chat as api
    from Mila_observatory.models import TestChatSendRequest

    action_journal.record_send_message(sleep_env.chat_id, "REAL_JOURNAL_SENTINEL", message_id="42")
    sleep_env.add_diary("REAL_DIARY_SENTINEL")
    assert "отправила короткое сообщение по уведомлению" in action_journal.get_journal_context().lower()
    assert "REAL_JOURNAL_SENTINEL" not in action_journal.get_journal_context()
    session = store.create_session(user_name="Тестер", state=state)
    other = store.create_session(user_name="Иной")
    sid = session["session_id"]
    store.add_diary_entry(sid, "OWN_TEST_DIARY")
    store.add_diary_entry(other["session_id"], "OTHER_TEST_DIARY_SENTINEL")
    touched = []
    def forbidden(*args, **kwargs):
        touched.append(1)
        raise AssertionError("real source read")
    for obj, func in (
        (pipeline_module, "get_journal_context"), (persona, "get_journal_context"),
        (persona, "get_today_diary_context"), (persona, "portrait_context"),
        (persona, "get_needs_tracker"), (persona, "get_recent_chunks"),
        (persona, "get_chat_alias"), (db, "get_available_chats"),
        (db, "get_bot_user_id"), (persona, "get_conn"),
    ):
        monkeypatch.setattr(obj, func, forbidden)

    fake = _FakeLLM([_reply("TEST_OUTBOUND_BODY" if state == "dialog" else "")])
    monkeypatch.setattr(ThinkPipeline, "main_llm", property(lambda self: fake))
    result = await api.send_test_message(sid, TestChatSendRequest(text="synthetic input"))
    detail = await api.get_test_session(sid)
    assert fake.calls and result.debug and not result.debug["error"]
    assert touched == []
    exposed = json.dumps([fake.calls, result.model_dump(), detail.model_dump()], default=str)
    assert "OWN_TEST_DIARY" in exposed
    for private in ("REAL_JOURNAL_SENTINEL", "REAL_DIARY_SENTINEL", "OTHER_TEST_DIARY_SENTINEL"):
        assert private not in exposed
    assert "TEST_OUTBOUND_BODY" not in capsys.readouterr().out
    assert sleep_env.diary_count() == 1
    assert "TEST_OUTBOUND_BODY" not in action_journal.get_journal_context()
    assert not list(sleep_env.log_dir.glob("*.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("broken_index", [False, True])
async def test_search_via_api_scopes_facts_before_rerank_and_never_repairs_files(
        broken_index, sleep_env, monkeypatch, tmp_path):
    import json
    from unittest.mock import AsyncMock
    import faiss
    import numpy as np
    from config import settings
    from core import db
    from core.llm.embeddings import EmbeddingClient
    from core.llm.reranker import reranker
    from Mila_observatory.api import test_chat as api
    from Mila_observatory.models import TestChatSendRequest

    session = store.create_session(user_name="Тестер")
    marker = "apple SIMULATED_FACT"
    other = "apple REAL_FACT_SENTINEL"
    db.ensure_user_exists(session["user_id"], session["user_name"])
    db.add_memory(user_id=session["user_id"], content=marker, faiss_id=812)
    db.add_memory(user_id=sleep_env.user_id, content=other, faiss_id=813)
    db.add_memory(user_id=session["user_id"], content="apple WRONG_PROVENANCE", faiss_id=814,
                  source_chat_id=sleep_env.chat_id, source_message_id="source123")
    index_dir = tmp_path / "vectors"
    index_dir.mkdir()
    path = index_dir / "facts.index"
    monkeypatch.setattr(settings, "FAISS_TEXT_PATH", str(path))
    if broken_index:
        path.write_bytes(b"synthetic unreadable index")
    else:
        index = faiss.IndexIDMap(faiss.IndexFlatL2(2))
        index.add_with_ids(np.array([[1., 0.]] * 3, dtype="float32"),
                           np.array([812, 813, 814], dtype="int64"))
        faiss.write_index(index, str(path))
    original = path.read_bytes()
    monkeypatch.setattr(EmbeddingClient, "embed", AsyncMock(return_value=[[1., 0.]]))
    seen = []
    async def rank(query, documents):
        seen.extend(documents)
        return [(d, 1.) for d in documents]
    monkeypatch.setattr(reranker, "rerank", rank)
    fake = _FakeLLM([
        {"thoughts": "", "tool_calls": [_tool_call("search_memory", '{"query": "apple"}')],
         "finish_reason": "tool_calls", "reasoning": ""},
        _reply("done"),
    ])
    monkeypatch.setattr(ThinkPipeline, "main_llm", property(lambda self: fake))
    result = await api.send_test_message(session["session_id"], TestChatSendRequest(text="find fruit"))
    assert not result.debug["error"] and len(fake.calls) == 2
    exposed = json.dumps([fake.calls, result.model_dump()], default=str)
    from Mila_observatory.api import users
    listed = await users.list_user_memories(session["user_id"], search=None, page=1, limit=20)
    assert [item.content for item in listed.items] == [marker]
    assert marker in exposed and other not in exposed and "WRONG_PROVENANCE" not in exposed
    assert seen == ([] if broken_index else [marker])
    assert sorted(index_dir.iterdir()) == [path] and path.read_bytes() == original
    assert ("semantic search unavailable" if broken_index else '"source": "faiss"') in exposed
    assert sleep_env.memory_count(other) == sleep_env.memory_count(marker) == 1


@pytest.mark.asyncio
async def test_legacy_projection_is_not_replayed_or_served_and_raw_rows_are_preserved(sleep_env):
    from Mila_observatory.api import test_chat as api
    session = store.create_session()
    sid = session["session_id"]
    conn = store._connect()
    with conn:
        for role, value in [("user", "old input"), ("assistant", "OLD_PRIVATE_PROJECTION")]:
            conn.execute("INSERT INTO test_chat_messages (session_id,role,content,debug_json,created_at) "
                         "VALUES (?,?,?,?,?)", (sid, role, value, '{"leak": "OLD_PRIVATE_DEBUG"}', store._now()))
        old_entry = conn.execute("INSERT INTO test_chat_diary "
                     "(session_id,entry_number,content_md,created_at,updated_at) VALUES (?,?,?,?,?)",
                     (sid, 1, "OLD_PRIVATE_DIARY", store._now(), store._now())).lastrowid
    assert not store.update_diary_entry(sid, old_entry, "modified")
    assert store.get_diary_context(sid) == ""
    assert await api.list_test_diary(sid) == []
    detail = await api.get_test_session(sid)
    assert detail.session.preview == "old input" and detail.session.message_count == 1
    assert [m.content for m in detail.messages] == ["old input"] and detail.messages[0].debug is None
    assert [m["role"] for m in store.build_history(sid)] == ["user"]
    assert conn.execute("SELECT COUNT(*) FROM test_chat_messages WHERE session_id=?", (sid,)).fetchone()[0] == 2
    assert conn.execute("SELECT content_md FROM test_chat_diary WHERE id=?", (old_entry,)).fetchone()[0] == "OLD_PRIVATE_DIARY"
    conn.close()
    store.append_message(sid, "assistant", "new reply", kind="bubble", debug={"scope":"new"})
    store.add_diary_entry(sid, "new diary")
    assert store.get_session(sid)["preview"] == "new reply"
    assert store.get_messages(sid)[-1]["debug"] == {"scope":"new"}
    assert "new diary" in store.get_diary_context(sid)


@pytest.mark.asyncio
async def test_manual_test_memory_uses_configured_synthetic_identity_and_preserves_legacy_rows(
        sleep_env, monkeypatch, tmp_path):
    """The actual Test Chat add-memory route works on the very first click."""
    import numpy as np
    from unittest.mock import AsyncMock
    from fastapi import HTTPException
    from core import db
    from core.memory.indexer import MemoryIndexer
    from core.memory.vector import VectorMemory
    from Mila_observatory.api import users, memory
    from Mila_observatory.models import MemoryCreateRequest, UserMemoryCreateRequest

    indexer = MemoryIndexer(
        vector=VectorMemory(str(tmp_path / "test-faiss.index"), dim=2),
        chunk_vector=VectorMemory(str(tmp_path / "test-chunks.index"), dim=2),
        embedder=SimpleNamespace(embed=AsyncMock(return_value=np.array([[1., 0.]], dtype="float32"))),
    )
    monkeypatch.setattr(memory, "get_indexer", lambda: indexer)

    session = store.create_session(user_name="Unique New Peer")
    uid = session["user_id"]
    req = UserMemoryCreateRequest(content="new test fact")
    fresh = await users.create_user_memory(uid, req)
    assert fresh.user_id == uid and fresh.content == req.content and fresh.indexed
    assert (await users.create_user_memory(uid, req)).mem_id == fresh.mem_id

    # No real conversation or arbitrary profile was created while permitting
    # a synthetic identity; use real database helpers on temporary storage.
    conn = db.get_conn()
    try:
        assert conn.execute("SELECT COUNT(*) FROM chats").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 2
    finally:
        conn.close()

    text = "independent confirmation"
    old_id = db.add_memory(user_id=uid, content=text, source_chat_id=sleep_env.chat_id,
                           source_message_id="old-1")
    confirmed = await users.create_user_memory(uid, UserMemoryCreateRequest(content=text))
    assert confirmed.mem_id != old_id and confirmed.indexed
    assert confirmed.source_chat_id is None and confirmed.source_message_id is None
    assert db.get_memory(old_id)["source_chat_id"] == sleep_env.chat_id
    assert (await users.create_user_memory(uid, UserMemoryCreateRequest(content=text))).mem_id == confirmed.mem_id
    with pytest.raises(HTTPException) as exc:
        await memory.get_memory(old_id)
    assert exc.value.status_code == 404

    # A configured identity cannot be used to mint a test fact that links
    # to an actual Telegram conversation.
    with pytest.raises(HTTPException) as exc:
        await memory.create_memory(MemoryCreateRequest(
            user_id=uid, content="cross scope", source_chat_id=sleep_env.chat_id))
    assert exc.value.status_code == 422

    # Orphaned/manual synthetic profiles and arbitrary fake IDs are not an
    # authorization substitute for an actual configured test interlocutor.
    db.ensure_user_exists("test-user:orphan")
    for denied_uid in ("test-user:orphan", "test-user:unknown"):
        with pytest.raises(HTTPException) as exc:
            await users.create_user_memory(denied_uid, req)
        assert exc.value.status_code == 404
        with pytest.raises(HTTPException) as exc:
            await memory.create_memory(MemoryCreateRequest(user_id=denied_uid, content=req.content))
        assert exc.value.status_code == 404
    assert db.search_memories_like(None, req.content, shared=True) == []
