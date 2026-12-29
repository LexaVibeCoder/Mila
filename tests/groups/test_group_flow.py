"""Cross-layer regressions from a typed TDLib update through delivery and recovery."""
import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest
from pytdbot import types as td

from core import db, delivery, presence
from core.groups import dispatch, focus, models, morning, recovery
from core.groups.controller import GroupController
from core.groups.queue import focus_snapshot
from core.sleep import state

NOTE = "line-1\n\nline-2"


def content(text, *, mention=False):
    entities = [td.TextEntity(offset=0, length=4, type=td.TextEntityTypeMentionName(user_id=42))] if mention else []
    return td.MessageText(text=td.FormattedText(text=text, entities=entities))


def act(name, **args):
    return {"tool_calls": [{"type": "function", "function": {
        "name": name, "arguments": json.dumps(args)}}]}


@pytest.fixture
def flow(enabled, bot, telegram, monkeypatch):
    """Keep the real router, locks, memory, approval checks, parser and send journal."""
    db.ensure_chat_exists("201")
    db.add_chunk("201", "201", "private-canary")
    presence.enter_dialog("201", "private-canary", journal=False)
    bot.groups.decide = AsyncMock(return_value="reply")
    bot.app.sendChatAction = AsyncMock(return_value=td.Ok())
    bot.app.sendMessage = AsyncMock(return_value=telegram(
        20, is_outgoing=True, sender_id=td.MessageSenderUser(user_id=42), content=content(NOTE)))
    bot.app.getMessages = AsyncMock(side_effect=lambda chat_id, message_ids:
                                    td.Messages(messages=[telegram(mid, chat_id=chat_id) for mid in message_ids]))
    bot.app.viewMessages = AsyncMock(return_value=td.Ok())
    monkeypatch.setattr(delivery.random, "uniform", lambda *_: 0)
    return bot


async def receive(bot, message):
    await bot.handle_new_message(bot.app, message)
    while running := tuple(bot.groups.decisions.running.values()):
        await asyncio.gather(*running)
        await asyncio.sleep(0)


@pytest.mark.parametrize("choice", ["silence", "send_message", "enter_dialog"])
async def test_real_choice_from_private(flow, telegram, database, monkeypatch, choice):
    bot = flow
    before = focus_snapshot()
    bot.groups.decide.side_effect = ["ignore", "reply", "ignore"]
    rows = [telegram(i, content=content(text)) for i, text in
            enumerate(("neighbour", "invitation", "correction"), 1)]
    for msg in rows[:2]:
        await receive(bot, msg)
    await receive(bot, rows[1])
    assert bot.groups.decide.await_count == 2
    assert "private-canary" not in str(bot.groups.decide.await_args_list)
    requests = []

    async def model(messages, tools, usage, **kwargs):
        requests.append(messages)
        if len(requests) == 1:
            if choice == "silence":
                return {"content": ""}
            alias = json.loads(messages[-1]["content"])["chat_alias"]
            if choice == "enter_dialog":
                await receive(bot, rows[2])
                return act(choice, chat_alias=alias, note="intent")
            return act(choice, chat_alias=alias, text=NOTE)
        return {"content": ""}

    monkeypatch.setattr(models, "complete", model)
    bot.groups.notices.clock = lambda: time.time() + 17
    assert await dispatch.dispatch(bot.groups)
    assert not await dispatch.dispatch(bot.groups)
    if choice != "enter_dialog":
        bot.app.viewMessages.assert_not_called()
    else:
        bot.app.viewMessages.assert_awaited_once()
        assert bot.app.viewMessages.await_args.kwargs["message_ids"] == [2]
    if choice == "enter_dialog":
        assert focus_snapshot() == ("-10", "3", before[-1]+1)
        topic = bot.app.getForumTopic.return_value
        topic.last_message, topic.unread_count, topic.last_read_inbox_message_id = rows[-1], 1, 2
        assert await bot.groups.dialog.step() == 0
        assert await bot.groups.dialog.step() is None
        shown = [json.loads(m["content"]) for m in requests[1][2:]]
        assert [row["text"] for row in shown] == ["neighbour", "invitation", "correction"]
        assert [row.get("invitation", False) for row in shown] == [False, True, False]
        assert database.execute("SELECT count(*) FROM group_seen").fetchone()[0] == 3
        assert bot.app.viewMessages.await_count == 2
        assert bot.app.viewMessages.await_args.kwargs["message_ids"] == [3]
        await receive(bot, telegram(4, content=content("next batch")))
        assert bot.groups.decide.await_count == 3
        assert len(requests) == 2
    else:
        assert focus_snapshot() == before and not focus.active()
        assert len(requests) == 1
        assert not database.execute("SELECT 1 FROM group_seen").fetchone()
    # Generic Liquid choices never get a brush-off grant, even if a model fabricates it.
    bot.app.sendMessage.assert_not_called()
    assert "private-canary" not in str(requests)
    assert database.execute("SELECT count(*) FROM private_chunks").fetchone()[0] == 1
    assert db.get_all_chat_ids_from_chunks() == ["201"]
    bot.handle_text_message.assert_not_called()


@pytest.mark.parametrize("phase", ["stop_during_model", "stop_during_typing", "lost_write", "lost_membership"])
async def test_permissions_change_in_flight(flow, telegram, api, database, monkeypatch, phase):
    bot = flow
    before = focus_snapshot()
    await receive(bot, telegram(1, content=content("name question", mention=True)))
    bot.groups.decide.assert_not_called()
    transitions = []

    async def revoke():
        response = await api.post("-10/stop")
        transitions.append((response.status_code, response.json()))

    async def model(messages, tools, usage):
        alias = json.loads(messages[-1]["content"])["chat_alias"]
        if phase == "stop_during_model":
            await revoke()
        if phase == "lost_membership":
            bot.app.getSupergroup.return_value.status = td.ChatMemberStatusLeft()
            return act("enter_dialog", chat_alias=alias, note="intent")
        return act("send_message", chat_alias=alias, text=NOTE)

    async def typing(**kwargs):
        if phase == "lost_write":
            bot.app.getChat.return_value.permissions.can_send_basic_messages = False
        else:
            await revoke()
        return td.Ok()

    bot.app.sendChatAction.side_effect = typing
    monkeypatch.setattr(models, "complete", model)
    bot.groups.notices.clock = lambda: time.time() + 3
    assert await dispatch.dispatch(bot.groups)
    assert transitions == ([(200, {"mode": "off"})] if phase.startswith("stop") else [])
    assert bot.app.sendChatAction.await_count == int(phase in ("stop_during_typing", "lost_write"))
    assert focus_snapshot() == before
    bot.app.sendMessage.assert_not_called()
    bot.app.viewMessages.assert_not_called()
    assert not database.execute("SELECT 1 FROM group_sends").fetchone()
    assert not database.execute("SELECT 1 FROM group_notices").fetchone()
    assert not database.execute("SELECT 1 FROM group_holds").fetchone()


async def test_restart_during_sleep_keeps_only_morning_summary(flow, telegram, monkeypatch, database):
    bot = flow
    assert state.set_state(state.SleepState.SLEEPING, session_id="night")
    for mid in (1, 2):
        await receive(bot, telegram(mid, date=int(time.time()), content=content("name missed", mention=True)))
    bot.groups.decide.assert_not_called()
    await bot.groups.close()
    bot.groups = GroupController(bot)
    await recovery.restore(bot.groups, recovery.prepare())
    model = AsyncMock(return_value={"content": ""})
    monkeypatch.setattr(models, "complete", model)
    assert not await dispatch.dispatch(bot.groups) and not await morning.review(bot.groups)
    model.assert_not_called()
    assert state.set_state(state.SleepState.AWAKE)
    assert not await morning.review(bot.groups)  # No interruption of the private dialog.
    presence.enter_rest(journal=False)
    assert await morning.review(bot.groups)
    assert not await morning.review(bot.groups)
    model.assert_awaited_once()
    assert "name missed" not in str(model.await_args)
    assert "private-canary" not in str(model.await_args)
    assert len(json.loads(model.await_args.args[0][-1]["content"])["missed"]) == 2
    assert not database.execute("SELECT 1 FROM group_seen").fetchone()
    bot.app.sendMessage.assert_not_called()
    bot.app.viewMessages.assert_not_called()


@pytest.mark.parametrize("removed", [False, True])
async def test_brush_off_depends_on_actual_preview(flow, telegram, database, removed, monkeypatch):
    bot = flow
    bot.groups.decide.return_value = "ignore"
    await receive(bot, telegram(1, content=content("name question", mention=True)))
    await receive(bot, telegram(2, content=content("clarification")))
    bot.groups.notices.clock = lambda: time.time() + 3
    shown = []

    async def model(messages, tools, usage):
        packet = json.loads(messages[-1]["content"])
        shown.extend(line["text"] for line in packet["lines"])
        if removed:
            bot.groups.delete(td.UpdateDeleteMessages(chat_id=-10, message_ids=[2], is_permanent=True))
        return act("send_message", chat_alias=packet["chat_alias"], text=NOTE)

    monkeypatch.setattr(models, "complete", model)
    assert await dispatch.dispatch(bot.groups)
    assert shown == ["name question", "clarification"]
    assert bot.app.sendMessage.await_count == int(not removed)
    assert bot.app.sendChatAction.await_count == int(not removed)
    assert bot.app.viewMessages.await_count == int(not removed)
    if not removed:
        assert bot.app.viewMessages.await_args.kwargs["message_ids"] == [1, 2]
    assert not database.execute("SELECT 1 FROM group_holds").fetchone()


@pytest.mark.parametrize("outcome", ["pending", "failed", "unknown", "wrong_topic"])
async def test_brush_off_receipt_needs_tdlib_acceptance(flow, telegram, database, monkeypatch, outcome):
    bot = flow
    await receive(bot, telegram(1, content=content("name question", mention=True)))
    bot.groups.notices.clock = lambda: time.time() + 3

    async def model(messages, tools, usage):
        return act("send_message", chat_alias=json.loads(messages[-1]["content"])["chat_alias"], text=NOTE)

    monkeypatch.setattr(models, "complete", model)
    if outcome == "unknown":
        bot.app.sendMessage.side_effect = TimeoutError()
    elif outcome == "failed":
        bot.app.sendMessage.return_value = td.Error(code=400)
    else:
        bot.app.sendMessage.return_value = telegram(-5, is_outgoing=True,
            sending_state=td.MessageSendingStatePending(),
            topic_id=td.MessageTopicForum(forum_topic_id=4 if outcome == "wrong_topic" else 3))
    assert await dispatch.dispatch(bot.groups)
    bot.app.sendMessage.assert_awaited_once()
    assert bot.app.viewMessages.await_count == int(outcome == "pending")
    if outcome == "pending":
        assert bot.app.viewMessages.await_args.kwargs["message_ids"] == [1]
        assert database.execute("SELECT status FROM group_sends").fetchone()[0] == "pending"


@pytest.mark.parametrize("choice", ["enter_dialog", "send_message"])
async def test_stop_during_preview_read_prevents_receipt(flow, telegram, api, monkeypatch, choice):
    bot = flow
    await receive(bot, telegram(1, content=content("name question", mention=True)))
    bot.groups.notices.clock = lambda: time.time() + 3

    async def model(messages, tools, usage):
        extra = {"text": NOTE} if choice == "send_message" else {"note": "intent"}
        return act(choice, chat_alias=json.loads(messages[-1]["content"])["chat_alias"], **extra)

    stopped = []

    async def lookup(**kwargs):
        stopped.append((await api.post("-10/stop")).status_code)
        return td.Messages(messages=[telegram(1)])

    bot.app.getMessages.side_effect = lookup
    monkeypatch.setattr(models, "complete", model)
    assert await dispatch.dispatch(bot.groups)
    assert stopped == [200]
    assert bot.app.sendMessage.await_count == int(choice == "send_message")
    bot.app.viewMessages.assert_not_called()
    assert not focus.active()


async def test_membership_revoked_while_reading(flow, telegram, database, monkeypatch):
    bot = flow
    msg = telegram(1, content=content("name question", mention=True))
    await receive(bot, msg)
    bot.groups.notices.clock = lambda: time.time() + 3
    topic = bot.app.getForumTopic.return_value
    topic.unread_count, topic.last_message, topic.last_read_inbox_message_id = 1, msg, 0

    async def model(messages, tools, usage, **kwargs):
        if len(messages) == 2:
            return act("enter_dialog", chat_alias=json.loads(messages[-1]["content"])["chat_alias"], note="intent")
        bot.app.getSupergroup.return_value.status = td.ChatMemberStatusLeft()
        return {"content": "line"}

    monkeypatch.setattr(models, "complete", model)
    assert await dispatch.dispatch(bot.groups) and focus.active()
    bot.app.viewMessages.assert_awaited_once()  # The entry preview preceded the revocation.
    bot.app.viewMessages.reset_mock()
    await bot.groups.dialog.step()
    assert not focus.active()
    assert not database.execute("SELECT 1 FROM group_seen").fetchone()
    bot.app.sendChatAction.assert_not_called()
    bot.app.viewMessages.assert_not_called()
    bot.app.sendMessage.assert_not_called()


async def test_notification_includes_only_its_verified_parent(flow, telegram, monkeypatch):
    bot = flow
    bot.groups.decide.return_value = "ignore"
    await receive(bot, telegram(1, content=content("specific parent")))
    await receive(bot, telegram(2, content=content("unrelated line")))
    await receive(bot, telegram(3, content=content("name which one?", mention=True),
                               reply_to=td.MessageReplyToMessage(chat_id=-10, message_id=1)))
    bot.groups.notices.clock = lambda: time.time() + 3
    model = AsyncMock(return_value={"content": ""})
    monkeypatch.setattr(models, "complete", model)
    assert await dispatch.dispatch(bot.groups)
    packet = json.loads(model.await_args.args[0][-1]["content"])
    assert packet["ongoing"] and not packet["initiative"]
    assert [(r["text"], r["trigger"]) for r in packet["lines"]] == [
        ("specific parent", False), ("name which one?", True)]
    assert packet["new_count"] == 1
    bot.app.viewMessages.assert_not_called()


@pytest.fixture
async def quiet_flow(flow, enabled, database, telegram):
    """Enroll synthetic active, fresh observations; age only the test clock data."""
    from core.groups import community, inbox, members
    from core.groups.policy import configure_group, policy_for
    from core.events import GroupEvent

    configure_group(enabled.key.chat_id, enabled.options.model_copy(update={"initiative": True}))
    policy = policy_for(enabled.key)
    presence.enter_rest(journal=False)
    # Genuine current observations from the same authorized topic. The receive
    # times are set to simulate 30 minutes passing, not delayed updates.
    now = time.time()

    def observe(mid, when, **overrides):
        event = GroupEvent(enabled.key, str(mid), "101", int(when), "alpha-"+str(mid), **overrides)
        with database:
            event = inbox.accept(database, event, now=when)
            if event:
                members.observe_sender(database, event)
                community.observe(database, event, flow.me)
        return event

    observe(1, now-1900)
    return flow, policy, observe, now


@pytest.mark.parametrize("choice", ["silence", "send_message", "enter_dialog"])
async def test_quiet_opportunity_one_choice_after_silence(quiet_flow, database, monkeypatch, choice):
    from core.groups import initiative

    bot, policy, observe, now = quiet_flow
    # First observation in a newly added group isn't enough to start a topic.
    assert not await initiative.review(bot.groups)
    observe(2, now-1850)
    assert await initiative.review(bot.groups)
    observed = []

    async def model(messages, tools, usage, **kwargs):
        packet = json.loads(messages[-1]["content"])
        observed.append(packet)
        assert packet["reason"] == "quiet_initiative"
        assert not packet["ongoing"]
        assert packet["initiative"] is True
        assert [line["text"] for line in packet["lines"]] == ["alpha-1", "alpha-2"]
        assert [tool["function"]["name"] for tool in tools] == ["enter_dialog"]
        assert "private-canary" not in str(messages)
        if choice == "silence":
            return {"content": ""}
        if choice == "enter_dialog":
            return act("enter_dialog", chat_alias=packet["chat_alias"], note="new idea")
        return act("send_message", chat_alias=packet["chat_alias"], text="new idea")

    monkeypatch.setattr(models, "complete", model)
    bot.groups.notices.clock = lambda: time.time() + 3
    assert await dispatch.dispatch(bot.groups)
    assert len(observed) == 1
    bot.app.sendMessage.assert_not_called()
    if choice == "enter_dialog":
        visit = focus.active()
        assert visit and not visit.anchor_id
        assert bot.groups.dialog.entry_note(visit) == "new idea"
        async def talking(messages, tools, usage, **kwargs):
            assert all(t["function"]["name"] != "send_message" for t in tools)
            assert json.loads(messages[1]["content"])["entry_note"] == "new idea"
            assert not any(json.loads(m["content"]).get("invitation") for m in messages[2:] if m["role"] == "user")
            return {"content": "new idea"}
        monkeypatch.setattr(models, "complete", talking)
        assert await bot.groups.dialog.step() == 0
        bot.app.sendMessage.assert_awaited_once()
        assert database.execute("SELECT via FROM group_sends").fetchone()[0] == "dialog"
        assert focus.leave(visit.generation, "test")
    else:
        assert not focus.active()
    assert not await initiative.review(bot.groups)
    # Durable claim is still used by a newly constructed controller.
    bot.groups = GroupController(bot)
    assert not await initiative.review(bot.groups)
    assert database.execute("SELECT claimed FROM group_quiet_opportunities").fetchone()[0]


@pytest.mark.parametrize("fence", ["muted", "shadow", "no_provider", "global_off", "private_busy", "new_event"])
async def test_quiet_fences(quiet_flow, runtime, database, fence):
    from core.groups import initiative
    from core.groups.policy import configure_group

    bot, policy, observe, now = quiet_flow
    observe(2, now-1850)
    if fence == "muted":
        configure_group(policy.key.chat_id, policy.options.model_copy(update={"mute_until": now+3600}))
    elif fence == "shadow":
        configure_group(policy.key.chat_id, policy.options.model_copy(update={"mode": "shadow"}))
    elif fence == "no_provider":
        configure_group(policy.key.chat_id, policy.options.model_copy(update={"providers": []}))
    elif fence == "global_off":
        runtime.set_group_defaults({"mode": "off", "external": False})
    elif fence == "private_busy":
        presence.enter_dialog("201", "private-canary", journal=False)
    else:
        observe(3, now-1)
    assert not await initiative.review(bot.groups)
    assert not bot.groups.notices.routes
    bot.app.sendMessage.assert_not_called()


async def test_quiet_draft_is_cancelled_by_new_incoming(quiet_flow, monkeypatch):
    from core.groups import initiative

    bot, _, observe, now = quiet_flow
    observe(2, now-1850)
    assert await initiative.review(bot.groups)

    async def model(messages, tools, usage, **kwargs):
        observe(3, now-1)
        return act("enter_dialog", chat_alias=json.loads(messages[-1]["content"])["chat_alias"],
                   note="stale idea")

    monkeypatch.setattr(models, "complete", model)
    bot.groups.notices.clock = lambda: time.time() + 3
    assert await dispatch.dispatch(bot.groups)
    bot.app.sendMessage.assert_not_called()
    assert not await initiative.review(bot.groups)


async def test_quiet_queued_idea_does_not_restore_after_restart(quiet_flow, database):
    from core.groups import initiative

    bot, _, observe, now = quiet_flow
    observe(2, now-1850)
    assert await initiative.review(bot.groups)
    assert database.execute("SELECT reason FROM group_notices").fetchone()[0] == "quiet_initiative"
    assert recovery.prepare() == []
    assert not database.execute("SELECT 1 FROM group_notices").fetchone()
    bot.groups = GroupController(bot)
    assert not await initiative.review(bot.groups)
    bot.app.sendMessage.assert_not_called()


async def test_ordinary_group_initiative_without_direct_invitation(flow, enabled, telegram, monkeypatch):
    from core.groups.policy import configure_group

    bot = flow
    configure_group(enabled.key.chat_id, enabled.options.model_copy(update={"initiative": True}))
    presence.enter_rest(journal=False)
    observed = []

    async def decide(signal, state):
        assert signal.reason == "background"
        assert state["relationships"]["group"] == "ordinary"
        observed.append(state)
        return "reply" if state["initiative"] else "ignore"

    bot.groups.decide = AsyncMock(side_effect=decide)
    at = int(time.time())
    await receive(bot, telegram(1, date=at, content=content("first topic")))
    await receive(bot, telegram(2, date=at+1, content=content("specific idea")))
    assert len(observed) == 2
    assert not observed[0]["initiative"] and observed[1]["initiative"]

    async def model(messages, tools, usage, **kwargs):
        packet = json.loads(messages[-1]["content"])
        assert packet["group_type"] == "ordinary" and packet["initiative"]
        assert "private-canary" not in str(messages)
        assert [t["function"]["name"] for t in tools] == ["enter_dialog"]
        return act("enter_dialog", chat_alias=packet["chat_alias"], note="another idea")

    monkeypatch.setattr(models, "complete", model)
    bot.groups.notices.clock = lambda: time.time() + 3
    assert await dispatch.dispatch(bot.groups)
    bot.app.sendMessage.assert_not_called()
    assert focus.active()
    async def talking(messages, tools, usage, **kwargs):
        assert json.loads(messages[1]["content"])["entry_note"] == "another idea"
        return {"content": "another idea"}
    monkeypatch.setattr(models, "complete", talking)
    assert await bot.groups.dialog.step() == 0
    bot.app.sendMessage.assert_awaited_once()


async def test_active_conversation_continues_without_background_decisions(
        flow, enabled, telegram, database, monkeypatch):
    from core.events import GroupEvent, GroupRoute
    from core.groups import inbox
    from core.groups.policy import configure_group

    bot = flow
    configure_group(enabled.key.chat_id, enabled.options.model_copy(update={"initiative": True}))
    presence.enter_rest(journal=False)
    bot.groups.decide.return_value = "ignore"
    await receive(bot, telegram(1, content=content("topic")))
    await receive(bot, telegram(2, content=content("name question", mention=True)))
    bot.groups.decide.assert_awaited_once()
    bot.groups.decide.reset_mock()
    bot.groups.notices.clock = lambda: time.time() + 3
    batches = []

    async def model(messages, tools, usage, **kwargs):
        packet = json.loads(messages[1]["content"])
        if "chat_alias" in packet:
            assert packet["ongoing"] and packet["initiative"]
            return act("enter_dialog", chat_alias=packet["chat_alias"], note="alpha intent")
        assert packet.get("entry_note") == (None if batches else "alpha intent")
        assert packet["initiative"]
        rows = [json.loads(m["content"]) for m in messages[2:] if m["content"].startswith("{")]
        batches.append([r["text"] for r in rows if r.get("new")])
        if len(batches) == 3:
            return {"content": NOTE}
        return {"content": ""}

    monkeypatch.setattr(models, "complete", model)
    assert await dispatch.dispatch(bot.groups)
    visit = focus.active()
    reader = bot.groups.dialog
    assert await reader.step() == 0
    route = GroupRoute(visit.key, "forum", "77", "alpha", "topic", True)
    for mid, offset in [(3, 70), (4, 310)]:
        when = visit.started + offset
        with database:
            event = inbox.accept(database, GroupEvent(visit.key, str(mid), "101", 123 + mid,
                                                      f"line-{mid}"), now=when)
        await bot.groups.on_candidate(visit.policy, route, event)
        assert focus.active().last_contact == when
        reader.clock = lambda: when + 2
        assert await reader.step() == 0
        assert await reader.step() is None
    assert batches == [["name question"], ["line-3"], ["line-4"]]
    bot.app.sendMessage.assert_awaited_once()
    bot.groups.decide.assert_not_called()
    assert not bot.groups.notices.take()


async def test_reply_at_review_continues_visit(flow, telegram, database, monkeypatch):
    bot = flow
    await receive(bot, telegram(1, content=content("name question", mention=True)))
    bot.groups.notices.clock = lambda: time.time() + 3
    model = AsyncMock(side_effect=[{"content": ""}, {"content": NOTE}])
    monkeypatch.setattr(models, "complete", model)
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    reader = bot.groups.dialog
    await reader.step()
    with database:
        focus.contact(database, visit.generation, visit.renew_at - 10)
    reader.clock = lambda: visit.renew_at + 1
    assert await reader.step() is None
    await receive(bot, telegram(2, content=content("next line")))
    assert await reader.step() == 0
    assert focus.active().renew_at > visit.renew_at
    assert "stay_in_group" in str(model.await_args.args[1])
    bot.app.sendMessage.assert_awaited_once()
    bot.groups.decide.assert_not_called()


async def test_quiet_route_timeout_does_not_block_dispatch(quiet_flow, telegram, monkeypatch):
    from core.groups import initiative, roster

    bot, _, observe, now = quiet_flow
    observe(2, now-1850)
    started, cancelled, invitation = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def stalled_route(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def model(messages, tools, usage, **kwargs):
        assert json.loads(messages[-1]["content"])["reason"] == "mention"
        invitation.set()
        return {"content": ""}

    monkeypatch.setattr(initiative, "ROUTE_TIMEOUT", .03)
    monkeypatch.setattr(roster, "resolve_route", stalled_route)
    monkeypatch.setattr(models, "complete", model)
    task = asyncio.create_task(dispatch.run(bot.groups))
    try:
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(cancelled.wait(), 2)
        await receive(bot, telegram(3, date=int(time.time()), content=content("question", mention=True)))
        bot.groups.notices.clock = lambda: time.time() + 3
        bot.groups.notices.changed.set()
        await asyncio.wait_for(invitation.wait(), 2)
        bot.app.sendMessage.assert_not_called()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
