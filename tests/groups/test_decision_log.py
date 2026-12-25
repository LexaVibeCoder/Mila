"""Only codes and local identifiers survive normal and exceptional group decisions."""
import asyncio
import time
from dataclasses import replace
from unittest.mock import AsyncMock

from core.groups import audit, dispatch, invalidation
from core.groups.attention import Signal


async def test_trace_is_content_free_and_only_contains_visited_stages(api, invitation, bot, database):
    data = replace(invitation.event, text="message-canary", author_name="name-canary")
    signal = replace(invitation, event=data)
    for stage, reason in (("event", "incoming"), ("route", "mention"), ("notification", "queued"),
                          ("choice", "silence"), ("choice", "output-canary"), ("prompt-canary", "reply")):
        audit.record(signal, stage, reason)
    response = await api.get("-10/decisions")
    assert response.status_code == 200
    item, = response.json()["items"]
    assert item["id"] == audit.trace(signal) and item["liquid"] == "direct"
    assert [step["reason"] for step in item["steps"]] == ["incoming", "mention", "queued", "silence", "error"]
    assert "canary" not in response.text and "message_id" not in response.text
    assert not (await api.get("-10/decisions?topic=4")).json()["items"]
    assert (await api.get("-10/decisions?hours=0")).status_code == 422
    assert (await api.get("-20/decisions")).status_code == 404


async def test_page_cursor_and_status_distinctions(api, invitation):
    for seq, kind, expected in [(1, "background", None), (2, "focused", None),
                                (3, "background", "coalesced"), (4, "background", "timeout"),
                                (5, "background", "ignore")]:
        signal = replace(invitation, event=replace(invitation.event, seq=seq))
        audit.record(signal, "route", kind)
        if expected:
            audit.record(signal, "liquid", expected)
    first = (await api.get("-10/decisions?limit=2")).json()
    second = (await api.get("-10/decisions", params={"before": first["next"]})).json()
    assert second["next"] is None
    assert [item["liquid"] for item in first["items"] + second["items"]] == [
        "decided", "error", "none", "bypassed", "none"]
    assert second["items"][0]["steps"][-1]["reason"] == "coalesced"
    assert len(second["items"][1]["steps"]) == 1


async def test_stop_and_refused_delivery_are_not_model_silence(api, invitation, bot, monkeypatch):
    monkeypatch.setattr(dispatch, "choose", AsyncMock(return_value=("send_message", {"text": "draft-canary"})))
    bot.groups.brush_off = AsyncMock(return_value="grant_denied")
    assert await dispatch.dispatch(bot.groups)
    data = (await api.get("-10/decisions")).json()
    assert "canary" not in str(data)
    assert [(r["stage"], r["reason"]) for r in data["items"][0]["steps"]] == [
        ("notification", "shown"), ("choice", "send_message"), ("delivery", "grant_denied")]
    assert bot.groups.notices.enqueue(invitation) == "queued"
    await api.post("-10/stop")
    item, = (await api.get("-10/decisions")).json()["items"]
    assert item["steps"][-1]["reason"] == "cancelled"


async def test_separate_expiry_and_safe_gateway_error(api, invitation, database, bot, telegram,
                                                       monkeypatch, capsys, caplog):
    audit.record(invitation, "event", "incoming")
    with database:
        database.execute("UPDATE group_log SET created=?", (time.time()-8*86400,))
    assert not (await api.get("-10/decisions?hours=400")).json()["items"]
    invalidation.maintain()
    assert not database.execute("SELECT 1 FROM group_log").fetchone()
    assert database.execute("SELECT 1 FROM group_inbox").fetchone()
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    bot.app.getChat.side_effect = RuntimeError("exception-canary")
    await bot.groups.resolve(bot.app, telegram(101))
    captured = capsys.readouterr()
    assert "canary" not in captured.out + captured.err + caplog.text

def test_quiet_initiative_has_independent_trace(invitation):
    assert audit.trace(replace(invitation, reason="quiet_initiative")) != audit.trace(invitation)
    assert audit.trace(replace(invitation, reason="reply_to_self")) == audit.trace(invitation)
