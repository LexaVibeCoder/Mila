"""Group visits follow conversation activity and explicit choices to stay or leave."""
import json
from unittest.mock import AsyncMock

import pytest

from core import presence
from core.events import GroupEvent
from core.groups import focus, inbox, models
from core.groups.policy import GroupOptions, configure_group, policy_for
from core.needs.tracker import NeedsTracker


@pytest.fixture
def opened(bot, invitation, monkeypatch):
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    monkeypatch.setattr(models, "complete", AsyncMock(return_value={"content": ""}))
    bot.groups.dialog.clock = lambda: visit.started+10
    return visit


async def test_without_initiative_background_and_typing_do_not_keep_focus(bot, database, telegram, opened):
    active = bot.groups.dialog
    await active.step()
    await bot.groups.resolve(bot.app, telegram(8))
    bot.messages.note_typing("-10")
    assert not focus.active().last_contact
    active.clock = lambda: opened.started + 91
    assert await active.step() is None
    assert presence.get_presence()["state"] == "rest"
    assert database.execute("SELECT exit_reason FROM group_visits").fetchone()[0] == "silent_timeout"
    bot.groups.decide = AsyncMock(return_value="ignore")
    await focus.route_tail(bot.groups)
    await focus.route_tail(bot.groups)
    for task in list(bot.groups.decisions.running.values()):
        await task
    bot.groups.decide.assert_awaited_once()


async def test_meaningful_contact_after_entry(bot, database, invitation, opened):
    await bot.groups.dialog.step()
    with database:
        direct = inbox.accept(database, GroupEvent(opened.key, "8", "101", 123, "question", mentions=("42",)))
    assert bot.groups.dialog.receives(opened.policy, invitation.route, direct)
    current = focus.active()
    assert current.last_contact == direct.received
    assert focus.idle_deadline(current) > opened.started + 91
    bot.groups.dialog.clock = lambda: focus.idle_deadline(current)+1
    await bot.groups.dialog.step()
    assert not focus.active()


def test_initiative_does_not_extend_visit_for_noise_or_late_arrivals(bot, enabled, database):
    from core import db
    from core.events import GroupRoute
    from core.groups.attention import Signal

    configure_group("-10", enabled.options.model_copy(update={"initiative": True}))
    policy = policy_for(enabled.key)
    route = GroupRoute(policy.key, "forum", "77", "alpha", "topic", True)
    db.ensure_user_exists("303", "test-hidden")
    with database:
        database.execute("UPDATE users SET relationship_type='blocked' WHERE user_id='303'")
        invite = inbox.accept(database, GroupEvent(policy.key, "1", "101", 123, "question", mentions=("42",)))
    bot.groups.notify(Signal(policy, route, invite, "mention"))
    bot.groups.notices.clock = lambda: invite.received + 3
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    for mid, fields in enumerate([{"text": "@user"}, {"forwarded": True}, {"author_id": "303"},
                                  {"service": "join"}, {"text": "", "kind": "photo"}, {}], 2):
        args = {"text": "line", "author_id": "101", **fields}
        when = visit.started + (91 if not fields else mid)
        with database:
            event = inbox.accept(database, GroupEvent(policy.key, str(mid), sent=123, **args), now=when)
        assert bot.groups.dialog.receives(policy, route, event)
        assert focus.active().last_contact is None


@pytest.mark.parametrize("decision", ["stay_in_group", "enter_rest", "silence", "error", "no_turn"])
async def test_fifteen_minute_review(opened, database, bot, decision, monkeypatch, telegram):
    active = bot.groups.dialog
    await active.step()
    with database:
        focus.contact(database, opened.generation, opened.renew_at-30)
    active.clock = lambda: opened.renew_at+1
    if decision != "no_turn":
        await bot.groups.resolve(bot.app, telegram(8))
    async def choose(messages, tools, *args, **kwargs):
        assert "stay_in_group" in str(tools) and "reply_in_group" in str(tools)
        if decision == "error":
            raise TimeoutError
        if decision == "silence":
            return {"content": ""}
        return {"tool_calls": [{"type": "function", "function": {"name": decision, "arguments": "{}"}}]}
    request = AsyncMock(side_effect=choose)
    monkeypatch.setattr(models, "complete", request)
    await active.step()
    assert request.await_count == int(decision != "no_turn")
    if decision == "stay_in_group":
        assert focus.active().renew_at > opened.renew_at
    elif decision == "no_turn":
        assert focus.active().renew_at == opened.renew_at
        active.clock = lambda: focus.idle_deadline(focus.active()) + 1
        assert await active.step() is None
        assert not focus.active()
    else:
        assert not focus.active()


async def test_rest_closes_only_the_visit(opened, database, bot, telegram, monkeypatch):
    rest = {"tool_calls": [{"type": "function", "function": {"name": "enter_rest", "arguments": "{}"}}]}
    monkeypatch.setattr(models, "complete", AsyncMock(return_value=rest))
    await bot.groups.dialog.step()
    assert not focus.active() and policy_for(opened.key) == opened.policy
    assert database.execute("SELECT exit_reason FROM group_visits").fetchone()[0] == "enter_rest"
    assert not database.execute("SELECT 1 FROM group_sends").fetchone()
    bot.groups.decide = AsyncMock(return_value="ignore")
    await bot.groups.resolve(bot.app, telegram(8))
    for task in list(bot.groups.decisions.running.values()):
        await task
    bot.groups.decide.assert_awaited_once()


async def test_silence_crossing_review_deadline_is_not_an_exit(opened, bot, database, telegram, monkeypatch):
    active = bot.groups.dialog
    await active.step()
    with database:
        focus.contact(database, opened.generation, opened.renew_at - 30)
    active.clock = lambda: opened.renew_at - 1
    await bot.groups.resolve(bot.app, telegram(8))

    async def slow_model(messages, tools, *args, **kwargs):
        assert "stay_in_group" not in str(tools)
        active.clock = lambda: opened.renew_at + 1
        return {"content": ""}

    monkeypatch.setattr(models, "complete", slow_model)
    await active.step()
    assert focus.active().renew_at == opened.renew_at
    assert await active.step() is None


async def test_model_mute_revokes_and_no_replay(opened, database, bot, monkeypatch, telegram):
    mute = {"tool_calls": [{"type": "function", "function": {
        "name": "mute_chat", "arguments": json.dumps({"duration_minutes": 5})}}]}
    monkeypatch.setattr(models, "complete", AsyncMock(return_value=mute))
    await bot.groups.dialog.step()
    assert not focus.active() and policy_for(opened.key).muted
    bot.groups.decide = AsyncMock()
    await bot.groups.resolve(bot.app, telegram(8))
    configure_group("-10", GroupOptions(mode="active", topics=["3"], providers=["main"]))
    await focus.route_tail(bot.groups)
    assert not bot.groups.notices.take() and not bot.groups.decisions.running
    bot.groups.decide.assert_not_called()
    assert database.execute("SELECT exit_reason FROM group_visits").fetchone()[0] == "muted"


def test_reading_does_not_repeat_effects():
    tracker = NeedsTracker()
    for _ in range(10):
        tracker.group_activity(spoke=False, now=100)
        tracker.group_activity(spoke=True, now=100)
    assert tracker._need_social_offset == -.15 and tracker._boredom_offset == -.03
    assert not tracker._fatigue_offset
