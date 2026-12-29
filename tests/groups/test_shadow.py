"""Synthetic updates exercise the real routing and audit chain with all effects fenced."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from core.groups import dispatch, models
from core.groups.policy import GroupOptions, configure_group
from core.groups.queue import focus_snapshot


@pytest.fixture
def shadow(bot, runtime, database):
    runtime.set_group_defaults({"mode": "shadow", "external": True})
    configure_group("-10", GroupOptions(mode="active", topics=["3"], providers=["main", "liquid"]))
    bot.groups.enter = AsyncMock()
    bot.groups.brush_off = AsyncMock()
    bot.app.viewMessages = AsyncMock()
    bot.app.sendMessage = AsyncMock()
    return bot.groups


async def drain(queue):
    while queue.running:
        await asyncio.gather(*list(queue.running.values()))
        await asyncio.sleep(0)


@pytest.mark.parametrize("choice", ["enter_dialog", "send_message"])
async def test_shadow_chain_without_live_effects(shadow, database, telegram, monkeypatch, choice):
    shadow.decide = AsyncMock(return_value="reply")
    before = focus_snapshot()
    await shadow.resolve(shadow.bot.app, telegram())
    await drain(shadow.decisions)
    shadow.notices.clock = lambda: shadow.decisions.clock() + 16  # include the high-fatigue delay

    async def answer(messages, tools, usage):
        args = {"chat_alias": json.loads(messages[-1]["content"])["chat_alias"]}
        if choice == "send_message":
            args["text"] = "output-canary"
        else:
            args["note"] = "intent"
        return {"tool_calls": [{"type": "function", "function": {"name": choice, "arguments": json.dumps(args)}}]}

    monkeypatch.setattr(models, "complete", answer)
    assert await dispatch.dispatch(shadow)
    rows = [dict(r) for r in database.execute("SELECT * FROM group_log ORDER BY id")]
    assert len({row["trace"] for row in rows}) == 1
    assert {row["mode"] for row in rows} == {"shadow"}
    expected = "forbidden_tool" if choice == "send_message" else choice
    assert [row["reason"] for row in rows] == ["incoming", "background", "reply", "queued", "shown", expected]
    assert all(word not in str(rows) for word in ("alpha", "user-1", "output-canary"))
    for table in ("users", "chats", "group_inbox", "group_profiles", "chat_members", "chunks",
                  "memories", "group_notices", "group_bookmarks"):
        assert not database.execute(f"SELECT 1 FROM {table}").fetchone()
    assert focus_snapshot() == before
    for func in (shadow.enter, shadow.brush_off, shadow.bot.app.sendMessage, shadow.bot.app.viewMessages):
        func.assert_not_called()
    await shadow.close()


async def test_shadow_errors_have_no_payload(shadow, database, telegram):
    shadow.decide = AsyncMock(side_effect=["missing_key", RuntimeError("error-canary"), "bad-canary"])
    for mid in (1, 2, 3):
        await shadow.resolve(shadow.bot.app, telegram(mid))
        await drain(shadow.decisions)
    rows = [dict(r) for r in database.execute("SELECT * FROM group_log WHERE stage='liquid' ORDER BY id")]
    assert [r["reason"] for r in rows] == ["missing_key", "error", "error"]
    assert "canary" not in str(rows)
    await shadow.close()


async def test_shadow_cancel_during_call(shadow, database, telegram):
    started = asyncio.Event()

    async def delayed(*_):
        started.set()
        await asyncio.Event().wait()

    shadow.decide = delayed
    await shadow.resolve(shadow.bot.app, telegram())
    await started.wait()
    await shadow.close()
    assert database.execute("SELECT reason FROM group_log WHERE stage='liquid'").fetchone()[0] == "cancelled"
    assert not shadow.stores.shadow
    shadow.bot.app.sendMessage.assert_not_called()
