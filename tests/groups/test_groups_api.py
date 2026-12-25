"""Cross-process operator controls with isolated stores and no live Telegram."""
import asyncio

import pytest

from core import db
from core.groups import focus
from core.groups.policy import policy_for


async def snapshot(api):
    response = await api.get(str(api.base_url).rstrip("/"))
    assert response.status_code == 200
    return response.json()


async def test_defaults_and_permissions(api, database, runtime):
    data = await snapshot(api)
    assert not data["groups"] and not data["defaults"]["external"]
    assert not data["defaults"]["auto_add"] and data["defaults"]["mode"] == "off"
    assert data["template"]["mode"] == "active" and data["template"]["initiative"]
    assert data["template"]["providers"] == ["liquid", "main"]
    assert data["template"]["sends_per_minute"] is None
    assert set(data["template"]["limits"].values()) == {None}
    assert "journal_details" not in data["template"]
    assert "api_base" not in str(data) and "api_key" not in str(data)
    local = dict(data["template"], mode="active", topics=["3"], initiative=True,
                 providers=["main", "night"], archive_days=14, diagnostic_days=2)
    edit = {"options": local, "expected_version": 0}
    assert (await api.put("-10", json=edit)).json() == {"version": 1}
    assert (await api.put("-10", json=edit)).status_code == 409
    assert (await snapshot(api))["groups"][0]["topics"][0]["mode"] == "off"
    change = {"options": {"mode": "shadow", "external": True}, "expected_version": data["version"]}
    assert (await api.put("defaults", json=change)).status_code == 200
    assert (await api.put("defaults", json=change)).status_code == 409
    row = (await snapshot(api))["groups"][0]
    assert row["options"] == local
    assert row["topics"][0]["providers"] == ["main"]
    assert not row["topics"][0]["initiative"] and row["topics"][0]["mode"] == "shadow"
    assert not database.execute("SELECT 1 FROM chats").fetchone()
    db.ensure_chat_exists("101", "private-1")
    assert (await api.put("101", json=edit)).status_code == 409
    assert (await api.put("bogus", json=edit)).status_code == 422
    assert (await api.put("-20", json={**edit, "options": {"topics": ["-1"]}})).status_code == 422
    assert (await api.post("-30/stop")).status_code == 404


@pytest.mark.parametrize("global_stop", [False, True])
async def test_stop_revokes_focus_and_keeps_history(api, bot, database, invitation, originals, global_stop):
    row = (await snapshot(api))["groups"][0]
    assert row["topics"][0]["notifications"] == 1
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    originals("8")
    page = await snapshot(api)
    assert page["groups"][0]["focus"] == "3"
    if global_stop:
        res = await api.put("defaults", json={"options": {"mode": "off"}, "expected_version": page["version"]})
    else:
        res = await api.post("-10/stop")
    assert res.status_code == 200
    assert not visit.current() and not invitation.valid(bot.groups)
    assert not database.execute("SELECT 1 FROM group_holds").fetchone()
    assert database.execute("SELECT 1 FROM group_message_meta").fetchone()
    row = (await snapshot(api))["groups"][0]
    assert not row["focus"] and row["last_exit"]["exit_reason"] == "disabled"
    assert not row["topics"][0]["providers"]
    assert row["topics"][0]["mode"] == "off"


@pytest.mark.parametrize("mode", ["active", "shadow"])
async def test_stop_during_liquid(api, bot, database, enabled, mode, runtime, telegram):
    runtime.set_group_defaults({"mode": mode, "external": True})
    controller = bot.groups
    gate = asyncio.Event()

    async def delayed(*_):
        gate.set()
        await asyncio.Event().wait()

    controller.decide = delayed
    await controller.resolve(bot.app, telegram())
    await asyncio.wait_for(gate.wait(), 2)
    await controller.resolve(bot.app, telegram(2))
    controller.reconcile()
    topic = (await snapshot(api))["groups"][0]["topics"][0]
    assert topic["waiting"] == topic["running"] == 1
    task = controller.decisions.running[enabled.key]
    assert (await api.post("-10/stop")).status_code == 200
    assert not database.execute("SELECT 1 FROM group_queue_depth").fetchone()
    controller.reconcile()
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled() and not controller.decisions.queues
    assert not controller.notices.routes and not controller.stores.shadow
    await controller.close()


async def test_explicit_stop_by_members_needs_own_release(api, enabled, database):
    with database:
        database.execute("INSERT INTO group_boundaries VALUES('-10','3',5678)")
    assert policy_for(enabled.key).muted
    path = "-10/topics/3/resume"
    assert (await api.post(path, json={"expected_version": 2})).status_code == 409
    assert (await snapshot(api))["groups"][0]["topics"][0]["boundary"] == 5678
    assert (await api.post(path, json={"expected_version": 1})).json() == {"version": 2}
    assert not enabled.current() and policy_for(enabled.key).active
