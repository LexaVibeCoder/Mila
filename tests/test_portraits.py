"""Night generation, durable publication and isolation of long-term portraits."""

import json
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from Mila_observatory.api.users import _user_detail, router
from core import db
from core.llm.persona import build_main_llm_system_prompt
from core.memory.portraits import apply_portrait, get_portrait, portrait_context
from core.sleep import manager, processes, state
from core.tools.executor import ToolExecutor

OWN_ID = "bot-1"


def _private_message(peer, body="alpha message"):
    db.ensure_user_exists(peer, f"Name {peer}")
    db.ensure_chat_exists(peer)
    db.add_chunk(peer, peer, body)


def _saved(peer):
    with closing(db.get_conn()) as conn:
        return get_portrait(conn, peer)


def _payload(text, fact_ids=None, expires_on=None):
    return {"thoughts": json.dumps({"items": [
        {"text": text, "fact_ids": fact_ids or [], "expires_on": expires_on},
    ]})}


async def test_portrait_stage_uses_new_facts_and_summary_and_publishes_only_at_commit(
        sleep_env, monkeypatch):
    peer = sleep_env.user_id
    db.set_bot_user_id(OWN_ID)
    _private_message(peer)
    session = sleep_env.begin_sleep(duration_minutes=10)

    async def summaries(sid):
        state.log_dialog_summary(sid, peer, "alpha summary", 1)
        return True, "ok"

    async def facts(_sid):
        db.add_memory(peer, "alpha fact")
        return True, "ok"

    client = SimpleNamespace(generate=AsyncMock(return_value=_payload("alpha portrait", [1])),
                             client=SimpleNamespace(close=AsyncMock()))
    monkeypatch.setattr(processes, "_create_night_llm", lambda: client)
    monkeypatch.setattr(processes, "process_dialog_summarization", summaries)
    monkeypatch.setattr(processes, "process_user_fact_extraction", facts)
    monkeypatch.setattr(processes, "process_diary_analysis", AsyncMock(return_value=(True, "ok")))
    monkeypatch.setattr(processes, "process_relationships", AsyncMock(return_value=(True, "ok")))

    assert (await processes.run_all_processes(session))[0]
    sent = json.loads(client.generate.call_args.kwargs["messages"][0]["content"])
    assert sent["сводка"] == "alpha summary"
    assert len(sent["факты"]) == 1
    assert sent["факты"][0]["новый"] and sent["факты"][0]["текст"] == "alpha fact"
    assert sent["отношение"]["оценка"] == 0
    assert _saved(peer) is None
    assert await manager.commit_all(session)
    assert _saved(peer)["portrait"] == "- alpha portrait"
    assert _user_detail(peer).saved_portrait.card == "alpha portrait"

    unchanged = sleep_env.begin_sleep(duration_minutes=10)
    assert (await processes.process_portraits(unchanged, lambda: client))[0]
    assert client.generate.await_count == 1
    await manager.rollback_all(unchanged)

    newer = sleep_env.begin_sleep(duration_minutes=10)
    _private_message(peer, "beta message")
    client.generate.return_value = _payload("beta portrait")
    assert (await processes.process_portraits(newer, lambda: client))[0]
    sent = json.loads(client.generate.call_args.kwargs["messages"][0]["content"])
    assert sent["прошлый портрет"][0]["text"] == "alpha portrait"
    assert len(sent["последние реплики"]) == 1
    assert sent["последние реплики"][0]["текст"] == "beta message"
    assert _saved(peer)["portrait"] == "- alpha portrait"
    await manager.rollback_all(newer)
    assert _saved(peer)["portrait"] == "- alpha portrait"

    failed = sleep_env.begin_sleep(duration_minutes=10)
    client.generate.return_value = _payload("unsupported portrait", [99])
    monkeypatch.setattr(processes, "process_dialog_summarization", AsyncMock(return_value=(True, "ok")))
    monkeypatch.setattr(processes, "process_user_fact_extraction", AsyncMock(return_value=(True, "ok")))
    assert (await processes.run_all_processes(failed))[0]
    assert json.loads(state.get_current_state()["processes_json"])["user_portraits"] == "failed"
    assert await manager.commit_all(failed)
    assert _saved(peer)["portrait"] == "- alpha portrait"

    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE memories SET content='revised fact' WHERE user_id=?", (peer,))
    assert _saved(peer) is None


async def test_portraits_in_prompt_and_search_are_scoped_and_bounded(sleep_env):
    db.set_bot_user_id(OWN_ID)
    for index in range(12):
        peer = f"peer-{index:02}"
        _private_message(peer)
        with closing(db.get_conn()) as conn, conn:
            conn.execute("UPDATE chunks SET time_start=? WHERE chat_id=?",
                         (f"2025-01-{index + 1:02}T00:00:00+00:00", peer))
            apply_portrait(conn, peer, {
                "items": [
                    {"text": f"expired {peer}", "expires_on": "2000-01-01", "facts": {}},
                    {"text": f"card {peer}", "expires_on": None, "facts": {}},
                    {"text": f"topic{index}", "expires_on": None, "facts": {}},
                ],
                "inputs": {}, "updated_at": "2025-02-01T00:00:00+00:00",
            })

    rest = portrait_context("peer-00", "peer-00", "rest", OWN_ID)
    assert rest.count("- Name") == 10
    assert rest.index("card peer-11") < rest.index("card peer-02")
    assert "card peer-01" not in rest
    assert "expired" not in rest and "topic11" not in rest

    focus = {"state": "dialog", "focus_chat_id": "peer-00"}
    prompt = build_main_llm_system_prompt("peer-00", chat_id="peer-00", my_user_id=OWN_ID, presence=focus)
    assert "card peer-00" in prompt and "topic0" in prompt
    assert "card peer-11" not in prompt and "expired peer-00" not in prompt
    assert "card peer-00" not in build_main_llm_system_prompt(
        "peer-00", chat_id="peer-00", my_user_id=OWN_ID, presence=focus, include_portraits=False,
    )

    executor = ToolExecutor(None, None, "peer-00", "peer-00")
    action = {"action_type": "search_memory", "params": {"query": "topic11", "source": "portraits"}}
    result = await executor.execute_action(action)
    assert [row["user_id"] for row in result["results"]] == ["peer-11"]
    assert "topic11" in result["context_addon"]
    assert (await executor.execute_action(action))["results"] == []
    sandbox = ToolExecutor(None, None, "test-user", "test-chat", sandbox=True)
    assert (await sandbox.execute_action(action))["results"] == []


async def test_portrait_api_creates_edits_and_retries_generation(sleep_env, monkeypatch):
    peer = sleep_env.user_id
    db.set_bot_user_id(OWN_ID)
    _private_message(peer)
    db.add_memory(peer, "alpha fact")
    app = FastAPI()
    app.include_router(router)
    _payload_valid = _payload("generated text", [1])["thoughts"]
    client = SimpleNamespace(
        generate=AsyncMock(side_effect=[{"thoughts": "{broken"}, {"thoughts": f"JSON:\n```json\n{_payload_valid}\n```"}]),
        client=SimpleNamespace(close=AsyncMock()),
    )
    monkeypatch.setattr(processes, "_create_night_llm", lambda: client)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
        url = f"/api/users/{peer}/portrait"
        created = await api.put(url, json={"revision": None, "items": ["alpha manual", "beta manual"]})
        assert created.status_code == 200
        assert created.json()["card"] == "alpha manual"
        assert client.generate.await_count == 0

        generated = await api.post(url)
        assert generated.status_code == 200
        assert generated.json()["items"] == ["generated text"]
        assert client.generate.await_count == 2
        sent = json.loads(client.generate.call_args.kwargs["messages"][0]["content"])
        assert sent["прошлый портрет"][0]["введён вручную"] is True
        assert _saved(peer)["portrait"] == "- generated text"

        rejected = await api.put(url, json={"revision": created.json()["revision"], "items": ["stale edit"]})
        assert rejected.status_code == 409
        saved = await api.put(url, json={
            "revision": generated.json()["revision"], "items": ["new first item", "generated text"],
        })
        assert saved.status_code == 200
        assert saved.json()["card"] == "new first item"
        with closing(db.get_conn()) as conn, conn:
            conn.execute("DELETE FROM memories WHERE user_id=?", (peer,))
        detail = await api.get(f"/api/users/{peer}")
        assert detail.json()["saved_portrait"]["items"] == ["new first item"]

        client.generate.side_effect = None
        client.generate.return_value = {"thoughts": '{"items":[]}'}
        assert (await api.post(url)).status_code == 422
        assert _saved(peer)["card"] == "new first item"


async def test_staged_night_portrait_does_not_overwrite_manual_edit(sleep_env, monkeypatch):
    peer = sleep_env.user_id
    db.set_bot_user_id(OWN_ID)
    _private_message(peer)
    app = FastAPI()
    app.include_router(router)
    client = SimpleNamespace(generate=AsyncMock(return_value=_payload("night text")),
                             client=SimpleNamespace(close=AsyncMock()))
    monkeypatch.setattr(processes, "_create_night_llm", lambda: client)
    url = f"/api/users/{peer}/portrait"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
        session = sleep_env.begin_sleep(duration_minutes=10)
        assert (await processes.process_portraits(session, lambda: client))[0]
        assert _saved(peer) is None
        assert (await api.post(url)).status_code == 409
        created = await api.put(url, json={"revision": None, "items": ["manual text"]})
        assert created.status_code == 200
        assert await manager.commit_all(session)
        assert _saved(peer)["card"] == "manual text"
