"""Main journal via ASGI, temporary SQLite, synthetic Telegram and model calls."""

import asyncio
import json
import os
import time
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from core import db
from core.groups import audit, dispatch, focus, inbox, models
from core.groups.policy import configure_group, policy_for
from Mila_observatory.api import pipeline


@pytest.fixture
async def journal(database, tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline.settings, "OBSERVATORY_HOST", "127.0.0.1")
    monkeypatch.setattr(pipeline.settings, "OBSERVATORY_PASSWORD", "")
    app = FastAPI()
    app.include_router(pipeline.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://127.0.0.1/api/pipeline/") as client:
        yield client


@pytest.fixture
def capture(invitation, bot, database):
    """No setup flag: every authorized active turn captures its visible context."""
    return invitation


async def test_mixed_journal_filters_and_history(journal, invitation, tmp_path, database):
    old = tmp_path / "pipeline_old.json"
    old.write_text(json.dumps({"chat_id": "private", "user_message": "old", "success": True}))
    os.utime(old, (1, 1))
    audit.record(invitation, "event", "incoming")
    audit.record(invitation, "liquid", "look")
    assert not (await journal.get("logs?chat_id=-10")).json()["items"]
    audit.record(invitation, "choice", "silence")
    audit.record(invitation, "choice", "send_message", turn_id="delivery")
    audit.record(invitation, "delivery", "grant_denied", turn_id="delivery")
    audit.record(invitation, "choice", "send_message", turn_id="uncertain")
    audit.record(invitation, "delivery", "pending", turn_id="uncertain")
    page = (await journal.get("logs?limit=2")).json()
    assert page["total"] == 4
    first, second = page["items"]
    assert first["group"]["status"] == "unconfirmed"
    assert second["group"]["outcome"] == "grant_denied" and not second["success"]
    legacy, file = (await journal.get("logs?limit=2&page=2")).json()["items"]
    assert file["filename"] == old.name and legacy["group"]["kind"] == "legacy"
    assert (await journal.get("logs?success_only=false")).json()["items"] == [second]
    assert (await journal.get("logs?chat_id=-10&success_only=true")).json()["items"] == [legacy]
    group, dm = (await journal.get("chats")).json()["items"]
    assert group["display_name"] == "alpha" and group["count"] == 3 and not group["user_id"]
    assert dm["chat_id"] == "private"
    path = "logs/" + legacy["filename"]
    detail = (await journal.get(path)).json()["data"]
    assert detail["success"] and "system_prompt" not in detail
    assert (await journal.get("logs/group_invalid")).status_code == 404
    with database:
        database.execute("UPDATE group_log SET created=0")
    assert (await journal.get(path)).status_code == 404
    assert (await journal.get("logs")).json()["items"] == [file]


async def test_default_captures_visible_context(journal, invitation, database, bot, monkeypatch):
    monkeypatch.setattr(models, "complete", AsyncMock(return_value={"content": ""}))
    assert await dispatch.dispatch(bot.groups)
    turn, = (await journal.get("logs")).json()["items"]
    assert turn["group"]["decision"] == "silence" and turn["success"]
    detail = await journal.get("logs/" + turn["filename"])
    assert "line-7" in detail.text and "llm_messages" in detail.text
    assert database.execute("SELECT 1 FROM group_turn_details").fetchone()


async def test_two_turns_on_one_invitation_and_one_turn_per_batch(journal, capture, database, bot, monkeypatch):
    from core.llm import persona

    monkeypatch.setattr(persona, "get_today_diary_context", lambda: "diary-canary")
    monkeypatch.setattr(persona, "get_journal_context", lambda **kwargs: "journal-canary")
    db.ensure_chat_exists("201")
    db.add_chunk("201", "201", "private-canary")
    seen = []

    async def answer(messages, tools, usage, **options):
        seen.append(messages)
        audit.request(messages, tools, model="test-group", max_tokens=123)
        if len(seen) == 1:
            packet = json.loads(messages[-1]["content"])
            return {"tool_calls": [{"type": "function", "function": {
                "name": "enter_dialog", "arguments": json.dumps({"chat_alias": packet["chat_alias"], "note": "note-canary"})}}]}
        return {"content": "", "reasoning": "hidden-canary", "headers": {"key": "header-canary"}}

    monkeypatch.setattr(models, "complete", answer)
    with database:
        inbox.accept(database, replace(capture.event, message_id="8", text="Authorization: Bearer synthetic-canary"))
    assert await dispatch.dispatch(bot.groups)
    assert await bot.groups.dialog.step() == 0
    assert len(seen) == 2
    assert json.loads(seen[1][1]["content"])["entry_note"] == "note-canary"
    for messages in seen:
        assert "private_memory" not in json.loads(messages[1]["content"])
        assert "self_activity" not in json.loads(messages[1]["content"])
        assert "journal-canary" in messages[0]["content"]
        assert "diary-canary" not in str(messages)
    listing = await journal.get("logs")
    assert "line-7" not in listing.text
    dialog, notice = listing.json()["items"]
    assert dialog["group"]["kind"] == "dialog" and notice["group"]["outcome"] == "enter_dialog"
    assert dialog["filename"] != notice["filename"]
    assert database.execute("SELECT count(*) FROM group_turn_details").fetchone()[0] == 2
    for i, row in enumerate((notice, dialog)):
        response = await journal.get("logs/" + row["filename"])
        assert "canary" not in response.text
        data = response.json()["data"]
        assert data["success"] and not data["error"]
        from core.action_journal import strip_activity
        assert data["system_prompt"] == strip_activity(seen[i][0]["content"]) and "line-7" in str(data["llm_messages"])
        assert data["group"]["topic"] == "3" and not data["user_id"]
        assert data["llm_iterations"][0]["model"] == "test-group"
        if not i:
            assert data["raw_llm_responses"][0]["tool_calls"][0]["name"] == "enter_dialog"
    assert "canary" not in str([row[0] for row in database.execute("SELECT body FROM group_turn_details")])
    assert not any(name.startswith("pipeline_") for name in os.listdir(pipeline.LOG_DIR))
    with database:
        inbox.remove(database, "-10", "7")
    assert not database.execute("SELECT 1 FROM group_turn_details").fetchone()
    assert "line-7" not in (await journal.get("logs/" + dialog["filename"])).text


async def test_protected_group_details(journal, capture, bot, monkeypatch):
    monkeypatch.setattr(models, "complete", AsyncMock(return_value={"content": ""}))
    assert await dispatch.dispatch(bot.groups)
    row, = (await journal.get("logs")).json()["items"]
    path = "logs/" + row["filename"]
    local = await journal.get(path)
    assert "line-7" in local.text and "no-store" in local.headers["cache-control"]
    for headers in ({"Host": "public.example"}, {"X-Forwarded-For": "192.0.2.1"}):
        assert "line-7" not in (await journal.get(path, headers=headers)).text
    monkeypatch.setattr(pipeline.settings, "OBSERVATORY_HOST", "0.0.0.0")
    restricted = await journal.get(path)
    assert "line-7" not in restricted.text and restricted.json()["data"]["group"]["restricted"]
    monkeypatch.setattr(pipeline.settings, "OBSERVATORY_USERNAME", "tester")
    monkeypatch.setattr(pipeline.settings, "OBSERVATORY_PASSWORD", "synthetic-password")
    assert (await journal.get(path)).status_code == 401
    assert (await journal.get(path, auth=("tester", "bad"))).status_code == 401
    assert "line-7" in (await journal.get(path, auth=("tester", "synthetic-password"))).text


async def test_search_iteration_context(journal, capture, bot, monkeypatch):
    assert focus.enter(bot.groups, bot.groups.notices.take())
    monkeypatch.setattr(bot.groups.dialog.recall, "find", AsyncMock(return_value=[]))
    search = {"tool_calls": [{"type": "function", "function": {
        "name": "search_memory", "arguments": json.dumps({"source": "messages", "query": "alpha"})}}]}
    monkeypatch.setattr(models, "complete", AsyncMock(side_effect=[search, {"content": ""}]))
    assert await bot.groups.dialog.step() == 0
    row, = (await journal.get("logs")).json()["items"]
    data = (await journal.get("logs/" + row["filename"])).json()["data"]
    first, second = data["llm_iterations"]
    assert first["response"]["tool_calls"][0]["name"] == "search_memory"
    assert second["system_prompt"] == data["system_prompt"]
    assert "search_memory" not in second["tools"]
    assert json.loads(second["context_delta"]["added_messages"][0]["content"]) == {"recall": []}


@pytest.mark.parametrize("reason", ["disable", "expire", "evict"])
async def test_revoke_or_expire(journal, capture, bot, database, monkeypatch, reason):
    monkeypatch.setattr(models, "complete", AsyncMock(side_effect=TimeoutError("secret-canary")))
    assert await dispatch.dispatch(bot.groups)
    row, = (await journal.get("logs?success_only=false")).json()["items"]
    path = "logs/" + row["filename"]
    detail = (await journal.get(path)).json()["data"]
    assert detail["error"] == "timeout" and not detail["success"]
    assert "line-7" in detail["user_message"] and "canary" not in str(detail)
    assert not detail["raw_llm_responses"]
    if reason == "disable":
        configure_group("-10", capture.policy.options.model_copy(update={"mode": "off"}))
    elif reason == "evict":
        with database:
            inbox.prune(database, now=time.time()+7*3600)
    else:
        with database:
            database.execute("UPDATE group_turn_details SET expires=0")
        assert "line-7" not in (await journal.get(path)).text
        with database:
            audit.prune(database, time.time())
    retained = database.execute("SELECT 1 FROM group_turn_details").fetchone()
    assert bool(retained) == (reason == "disable")  # Pause hides; expiry/forgetting remove.
    assert "line-7" not in (await journal.get(path)).text


async def test_shadow_never_persists_context(journal, capture, database, runtime, bot, telegram, monkeypatch):
    runtime.set_group_defaults({"mode": "shadow", "external": True})
    bot.groups.decide = AsyncMock(return_value="reply")
    monkeypatch.setattr(models, "complete", AsyncMock(return_value={"content": ""}))
    await bot.groups.resolve(bot.app, telegram())
    while bot.groups.decisions.running:
        await asyncio.gather(*bot.groups.decisions.running.values())
        await asyncio.sleep(0)
    bot.groups.notices.clock = lambda: time.time() + 16
    assert await dispatch.dispatch(bot.groups)
    row, = (await journal.get("logs")).json()["items"]
    assert row["group"]["mode"] == "shadow"
    assert "llm_messages" not in (await journal.get("logs/" + row["filename"])).text
    assert not database.execute("SELECT 1 FROM group_turn_details").fetchone()
    await bot.groups.close()

async def test_budget_and_discovery_edits_preserve_current_journal(journal, api, capture, bot, monkeypatch):
    monkeypatch.setattr(models, "complete", AsyncMock(return_value={"content": ""}))
    assert await dispatch.dispatch(bot.groups)
    turn, = (await journal.get("logs")).json()["items"]
    path = "logs/" + turn["filename"]
    assert "line-7" in (await journal.get(path)).text
    before = (await api.get(str(api.base_url).rstrip("/"))).json()
    group, = before["groups"]
    options = dict(group["options"], sends_per_minute=1, journal_details=False)
    assert (await api.put("-10", json={"options": options, "expected_version": group["version"]})).is_success
    assert "line-7" in (await journal.get(path)).text
    defaults = dict(before["defaults"], auto_add=True)
    assert (await api.put("defaults", json={"options": defaults, "expected_version": before["version"]})).is_success
    assert "line-7" in (await journal.get(path)).text
    assert (await api.post("-10/stop")).is_success
    detail = await journal.get(path)
    assert detail.is_success and "line-7" not in detail.text
    page = (await api.get(str(api.base_url).rstrip("/"))).json()
    group, = page["groups"]
    resume = dict(group["options"], mode="active")
    assert (await api.put("-10", json={"options": resume, "expected_version": group["version"]})).is_success
    assert "line-7" in (await journal.get(path)).text
    # Unlike a pause, revoking and later re-granting main access cannot resurrect
    # the stale read grant. The turn itself is still listed in the journal.
    for providers in ([], resume["providers"]):
        current = (await api.get(str(api.base_url).rstrip("/"))).json()["groups"][0]
        edit = {"options": dict(resume, providers=providers), "expected_version": current["version"]}
        assert (await api.put("-10", json=edit)).is_success
        safe = await journal.get(path)
        assert safe.is_success and "line-7" not in safe.text


async def test_cancelled_dialog_is_recorded(journal, capture, bot, monkeypatch):
    assert focus.enter(bot.groups, bot.groups.notices.take())
    started, hold = asyncio.Event(), asyncio.Event()

    async def blocked(*args, **kwargs):
        started.set()
        await hold.wait()

    monkeypatch.setattr(models, "complete", blocked)
    task = asyncio.create_task(bot.groups.dialog.step())
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    turn, = (await journal.get("logs")).json()["items"]
    assert turn["group"]["kind"] == "dialog" and turn["group"]["outcome"] == "cancelled"


async def test_remove_preserves_turn_and_restores_its_existing_read_grant(journal, api, capture, bot, database, monkeypatch):
    monkeypatch.setattr(models,'complete',AsyncMock(return_value={'content':''}))
    assert await dispatch.dispatch(bot.groups)
    turn,=(await journal.get('logs')).json()['items']
    path='logs/'+turn['filename']
    assert 'line-7' in (await journal.get(path)).text
    group,=(await api.get(str(api.base_url).rstrip('/'))).json()['groups']
    counts=[database.execute('SELECT count(*) FROM '+table).fetchone()[0] for table in ('group_log','group_turn_details')]
    removed=await api.delete('-10',params={'expected_version':group['version']})
    assert removed.is_success
    assert [database.execute('SELECT count(*) FROM '+table).fetchone()[0] for table in ('group_log','group_turn_details')]==counts
    assert any(item['filename']==turn['filename'] for item in (await journal.get('logs')).json()['items'])
    # A removed group follows the existing stopped-group detail guard: stored but not disclosed.
    assert 'line-7' not in (await journal.get(path)).text
    restored=await api.post('-10/restore',json={'expected_version':removed.json()['version']})
    assert restored.is_success
    assert 'line-7' in (await journal.get(path)).text
