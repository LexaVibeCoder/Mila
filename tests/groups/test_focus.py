"""One focus across private messages and topics. No late claim may win twice."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import db, presence
from core.delivery import TurnContext
from core.events import ConversationKey, GroupEvent, GroupRoute
from core.groups import focus, inbox, private
from core.groups.attention import Signal
from core.groups.policy import GroupOptions, configure_group, policy_for
from core.groups.queue import focus_snapshot
from core.groups.schema import bind_route
from core.llm.persona import load_prompt


def invite(database, bot, topic, mid):
    key = ConversationKey("-10", topic)
    route = GroupRoute(key, "forum", "77", "group-canary", "topic-canary", True)
    with database:
        bind_route(database, route)
        event = inbox.accept(database, GroupEvent(key, str(mid), "101", mid, "secret-line", mentions=("42",)))
    notice = bot.groups.notices
    assert notice.enqueue(Signal(policy_for(key), route, event, "mention")) == "queued"
    with database:
        database.execute("UPDATE group_notices SET ready=0")
    return notice.take()


async def test_two_topics_and_private_race(database, bot, enabled):
    configure_group("-10", GroupOptions(mode="active", topics=["3", "4"], providers=["main"]))
    presence.enter_dialog("201", "private-canary", journal=False)
    first, second = invite(database, bot, "3", 1), invite(database, bot, "4", 2)
    assert first.focus == second.focus
    assert await bot.groups.enter(first) == "enter_dialog"
    visit = focus.active()
    assert visit.snapshot == ("-10", "3", first.focus[-1]+1)
    assert bot.groups.focus_changed.is_set() and visit.entry_seq == first.primary.event.seq
    assert not first.valid(bot.groups) and second.valid(bot.groups)
    assert not focus.enter(bot.groups, second)
    assert not presence.is_in_dialog_with("-10")
    assert not TurnContext("t", "201", "101", presence.get_presence()).resolve_target()
    presence.enter_dialog("201", journal=False)
    assert not visit.current() and not focus.active()
    assert not focus.enter(bot.groups, second)
    assert not focus.leave(visit.generation, "late_exit")
    assert db.is_group_chat("-10")
    assert database.execute("SELECT exit_reason FROM group_visits").fetchone()[0] == "switched"
    with pytest.raises(ValueError):
        presence.enter_dialog("-10", journal=False)


async def test_new_direct_before_boundary_is_pinned(invitation, bot, database):
    first = bot.groups.notices.take()
    with database:
        new = inbox.accept(database, GroupEvent(invitation.event.key, "8", "102", 125, "extra", mentions=("42",)))
    bot.groups.notify(Signal(invitation.policy, invitation.route, new, "mention"))
    visit = focus.enter(bot.groups, first)
    assert visit.entry_seq == new.seq and not visit.seen_seq
    assert {r[0] for r in database.execute("SELECT message_id FROM group_holds WHERE owner=?",
                                         (visit.owner,))} == {"7", "8"}
    assert not database.execute("SELECT 1 FROM group_notices").fetchone()
    assert not bot.app.getChat.called
    assert focus.leave(visit.generation, "exit")
    assert not database.execute("SELECT 1 FROM group_holds").fetchone()
    assert presence.get_presence()["state"] == "rest"


@pytest.mark.parametrize("decision", ["enter_dialog", "send_message", "silence", "plain_text", "race"])
async def test_reverse_notification(database, bot, invitation, monkeypatch, decision):
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    db.ensure_user_exists("201", "private-actor")
    db.ensure_chat_exists("201", "private-chat")
    with database:
        database.execute("UPDATE users SET relationship_type='friend' WHERE user_id='201'")
    monkeypatch.setattr(private, "get_portrait", lambda conn, uid: {"card": "sender-card"})
    gateway = AsyncMock()
    monkeypatch.setattr(private, "deliver_messages", gateway)

    async def generate(messages, **kwargs):
        assert messages[0]["content"].count(load_prompt("persona/shared")) == 1
        assert "line-7" not in str(messages)
        assert "private-line" in str(messages)
        packet = json.loads(messages[-1]["content"])
        # Private notification gets the authorized group location as a data label,
        # never the group's transcript or an instruction in the system prompt.
        assert 'группа="alpha' in messages[0]["content"]
        assert "self_activity" not in packet
        assert packet["chat_label"] == "Личка · private-chat"
        assert packet["relationship"] == private.private_relationship("201")
        assert packet["portrait"] == "sender-card"
        alias = packet["chat_alias"]
        args = {"chat_alias": alias}
        if decision == "send_message":
            args["text"] = "note"
        if decision == "race":
            presence.enter_rest(journal=False)
        if decision in ("silence", "plain_text"):
            return {"finish_reason": "stop", "thoughts": "" if decision == "silence" else "unexpected"}
        return {"finish_reason": "tool_calls", "tool_calls": [{"type": "function", "function": {
            "name": "enter_dialog" if decision == "race" else decision, "arguments": json.dumps(args)}}]}

    bot.pipeline = SimpleNamespace(main_llm=SimpleNamespace(generate=AsyncMock(side_effect=generate)))
    entered = await private.choose(bot, bot.app, "201", "201", "private-line", presence.get_presence(), lambda: False)
    assert entered == (decision == "enter_dialog")
    if entered:
        assert presence.is_in_dialog_with("201") and not visit.current()
    elif decision != "race":
        assert focus_snapshot() == visit.snapshot
    else:
        assert presence.get_presence()["state"] == "rest"
    assert gateway.await_count == int(decision == "send_message")
    if gateway.called:
        assert gateway.await_args.kwargs["target"] == "201"
