"""Simulate process loss with real SQLite and typed, local-only TDLib responses."""
import time
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from pytdbot import types as td

from core import delivery, presence
from core.chat_deletion import disable_group
from core.events import GroupEvent
from core.groups import audit, budget, focus, inbox, notices, outbox, recovery
from core.groups.controller import GroupController
from core.groups.queue import focus_snapshot
from core.sleep import state
from core.tg_adapter import GroupSendResult


def restart(bot):
    bot.groups = GroupController(bot)
    bot.app.sendMessage = AsyncMock()
    bot.app.viewMessages = AsyncMock()
    return recovery.prepare()


async def test_restart_closes_visit_and_does_not_dispatch_tail(bot, invitation, database):
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    with database:
        inbox.accept(database, replace(invitation.event, message_id="8", seq=0))
        budget._reserve(database, invitation.policy, "main", 0, time.time())
    assert restart(bot) == []
    assert not visit.current()
    assert focus_snapshot() == (None, None, visit.generation + 1)
    assert tuple(database.execute("SELECT exit_reason,routed FROM group_visits").fetchone()) == ("restart", 1)
    assert not database.execute("SELECT 1 FROM group_holds").fetchone()
    assert database.execute("SELECT status FROM group_calls").fetchone()[0] == "interrupted"
    await focus.route_tail(bot.groups)
    assert not bot.groups.notices.routes
    bot.app.getChat.assert_not_called()


async def test_fresh_notices_restored_once_and_private_focus_unchanged(bot, invitation, database):
    presence.enter_dialog("201", "private-1", journal=False)
    before = focus_snapshot()
    recovered = restart(bot)
    assert not bot.groups.notices.take()
    assert len(recovered) == 1
    await recovery.restore(bot.groups, recovered)
    assert before == focus_snapshot()
    assert bot.groups.notices.take().primary.event.ref == invitation.event.ref
    assert not bot.groups.notices.take()
    assert not restart(bot)  # crash while the decision model was processing the notice
    assert not database.execute("SELECT 1 FROM group_notices").fetchone()
    assert not database.execute("SELECT 1 FROM group_holds").fetchone()
    assert not database.execute("SELECT 1 FROM group_calls").fetchone()


@pytest.mark.parametrize("reason", ["sleep", "expired", "changed", "disabled", "inaccessible", "deleted"])
async def test_restart_discards_stale_work(bot, invitation, database, reason):
    if reason == "sleep":
        state._ensure_sleep_tables()
        with database:
            database.execute("UPDATE sleep_state SET state='sleeping'")
    if reason == "expired":
        with database:
            database.execute("UPDATE group_notices SET expires=1")
    if reason == "changed":
        with database:
            database.execute("UPDATE group_notices SET version=56")
    recovered = restart(bot)
    if reason == "disabled":
        disable_group("-10")
    if reason == "deleted":
        with database:
            inbox.remove(database, "-10", "7")
    if reason == "inaccessible":
        bot.app.getSupergroup.return_value = td.Supergroup(id=77, status=td.ChatMemberStatusLeft(), is_forum=True)
    await recovery.restore(bot.groups, recovered)
    if reason in ("sleep", "disabled", "expired", "changed"):
        bot.app.getChat.assert_not_called()
    assert not bot.groups.notices.take()
    assert not database.execute("SELECT 1 FROM group_notices").fetchone()
    assert not database.execute("SELECT 1 FROM group_holds").fetchone()
    bot.app.sendMessage.assert_not_called()
    bot.app.viewMessages.assert_not_called()


@pytest.mark.parametrize("case", ["confirmed", "failed", "wrong_topic", "uncertain", "cancelled"])
async def test_restart_during_delivery_never_resends(bot, telegram, invitation, database, case):
    notice = bot.groups.notices.take()
    plan = delivery.plan_brush_off(bot.groups, notice, {"chat_alias": notice.alias, "text": "line"})
    sending_id = outbox.reserve(plan, 0)
    assert sending_id
    if case != "uncertain":
        outbox.settle(plan, 0, GroupSendResult("pending", temporary_id="-5"))
    recovered = restart(bot)
    assert not notice.valid(bot.groups)
    response = telegram(18, is_outgoing=True, sender_id=td.MessageSenderUser(user_id=42))
    if case == "failed":
        response.sending_state = td.MessageSendingStateFailed(error=td.Error(code=400))
    elif case == "wrong_topic":
        response.topic_id = td.MessageTopicForum(forum_topic_id=4)
    elif case == "cancelled":
        disable_group("-10")
    bot.app.getMessageLocally = AsyncMock(return_value=response)
    bot.app.getChatHistory = AsyncMock(return_value=td.Messages(messages=[response]))
    await recovery.restore(bot.groups, recovered)
    if case == "uncertain":
        bot.app.getChatHistory.assert_awaited_once_with(chat_id=-10, limit=50, only_local=True)
    if case == "cancelled":
        bot.app.getMessageLocally.assert_not_called()
    expected = {"wrong_topic": "pending", "uncertain": "unknown", "cancelled": "pending"}.get(case, case)
    assert outbox.previous(plan.turn_id) == expected
    assert await delivery.deliver_group(bot.groups, plan) == expected
    assert database.execute("SELECT count(*) FROM group_message_meta").fetchone()[0] == (case == "confirmed")
    bot.app.sendMessage.assert_not_called()
    bot.app.viewMessages.assert_not_called()


def test_topic_capacity_preserves_direct_and_sheds_old_background(invitation, bot, database, monkeypatch):
    monkeypatch.setattr(notices, "MAX_REASONS", 3)
    for i in range(8, 24):
        with database:
            event = inbox.accept(database, GroupEvent(invitation.event.key, str(i), "101", i, "line"))
        bot.groups.notify(replace(invitation, event=event, reason="liquid"))
    assert {r[0] for r in database.execute("SELECT message_id FROM group_notices")} == {"7", "22", "23"}
    assert database.execute("SELECT count(*) FROM group_holds").fetchone()[0] == 3
    with database:
        audit.prune(database, time.time() + 2000)
        inbox.prune(database, now=time.time() + 2000)
    assert not database.execute("SELECT 1 FROM group_notices").fetchone()
    assert not database.execute("SELECT 1 FROM group_holds").fetchone()


def test_quiet_shadow_data_is_pruned_without_a_new_event(enabled, runtime, bot):
    from core.groups.policy import policy_for

    runtime.set_group_defaults({"mode": "shadow", "external": True})
    policy = policy_for(enabled.key)
    with bot.groups.stores.open(policy, write=True) as conn:
        inbox.accept(conn, GroupEvent(enabled.key, "8", "101", 100, "line"), now=100)
    bot.groups.stores.prune(100 + inbox.DEFAULTS.seconds + 1)
    assert not conn.execute("SELECT 1 FROM group_inbox").fetchone()
    assert conn.execute("SELECT 1 FROM group_receipts").fetchone()
    bot.groups.stores.prune(100 + inbox.DEFAULTS.receipt_seconds + 1)
    assert not bot.groups.stores.shadow


async def test_local_pending_identifier_and_unrelated_send(bot, invitation, telegram, database):
    notice = bot.groups.notices.take()
    plan = delivery.plan_brush_off(bot.groups, notice, {"chat_alias": notice.alias, "text": "line"})
    sending_id = outbox.reserve(plan, 0)
    recovered = restart(bot)
    bot.app.getChatHistory = AsyncMock(return_value=td.Messages(messages=[
        telegram(-7, is_outgoing=True, sending_state=td.MessageSendingStatePending(sending_id=sending_id+1)),
        telegram(-9, is_outgoing=True, sending_state=td.MessageSendingStatePending(sending_id=sending_id)),
    ]))
    await recovery.restore(bot.groups, recovered)
    assert tuple(database.execute("SELECT temporary_id,status FROM group_sends").fetchone()) == ("-9", "pending")
    bot.app.sendMessage.assert_not_called()
