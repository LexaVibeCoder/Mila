"""The group model never receives private facts, private names or unsupported derivative text."""
import json
from unittest.mock import AsyncMock

import pytest

from core import db, delivery
from core.events import GroupEvent
from core.groups import audience, context, episodes, focus, inbox, liquid, members, summaries
from core.tools.executor import ToolExecutor


def test_card_prompt_and_revocation(originals, invitation, database, bot):
    e = originals(1, "origin")
    hidden = db.add_memory("101", "private-canary")
    shared = db.add_memory("101", "shared-claim")
    with database:
        database.execute("UPDATE users SET preferred_name='private-name' WHERE user_id='101'")
        database.execute("UPDATE memories SET private_origin=0 WHERE mem_id=?", (shared,))
        audience.prove(database, "fact", shared, 1, e.key, [e.ref], scope="author")
        fragment, = episodes.plan(database, e.key, night=True)
        summary = summaries.Summary(items=[
            summaries.Finding(kind="topic", by="p1", evidence=["m1"], text=marker)
            for marker in ("visible-summary", "closed-summary")])
        assert summaries.publish(database, invitation.policy, fragment, summary)
        database.execute("UPDATE memory_evidence SET scope='sensitive' WHERE item_id=?",
                         (fragment.id + ".1.1",))
        for item, kind, scope in (("visible-item", "portrait", "topic"), ("closed-item", "portrait", "sensitive")):
            database.execute("""
                INSERT INTO group_items(id,kind,subject,version,body,created,status)
                VALUES(?,?,?,1,?,1,'current')
            """, (item, kind, "101" if kind == "portrait" else "", item))
            audience.prove(database, kind, item, 1, e.key, [e.ref], scope=scope)
    assert audience.private_continuation(database, "101") == ["shared-claim"]
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    data = context.build(database, visit, visit.entry_seq, bot.me)
    payload = str(data.messages)
    for marker in ("visible-item", "visible-summary", "shared-claim"):
        assert marker in payload
    for marker in ("closed-item", "closed-summary", "private-name", "private-canary", hidden, shared):
        assert marker not in payload
    turn = delivery.TurnContext.for_group(data, invitation.route)
    with database:
        database.execute("UPDATE memory_evidence SET revoked=1 WHERE item_id=?", (shared,))
    assert not data.valid(database)
    assert not turn.group_plan("plain_text", {"text": "line"})
    assert not audience.private_continuation(database, "101")


def test_old_roster_and_blocked_sources_removed(originals, database, enabled, bot):
    from core.events import GroupRoute
    from core.groups.attention import Signal
    old = originals(1, "stale-marker")
    with database:
        members.observe(database, "-10", members.Member("102", "actor-2"), source="update")
        database.execute("UPDATE users SET relationship_type='blocked' WHERE user_id='101'")
        blocked = inbox.accept(database, GroupEvent(enabled.key, "2", "101", 125, "blocked-marker"))
        new = inbox.accept(database, GroupEvent(enabled.key, "3", "102", 128, "new", parent_id="1"))
    assert not audience.permits_original(database, enabled, old)
    assert not audience.permits_original(database, enabled, blocked)
    signal = Signal(enabled, GroupRoute(enabled.key, "forum", "77"), new, "liquid")
    assert "marker" not in str(liquid.build_state(database, signal, bot.me, anchors=(old,)))
    bot.groups.notify(signal)
    with database:
        database.execute("UPDATE group_notices SET ready=0")
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    data = context.build(database, visit, visit.entry_seq, bot.me)
    assert "marker" not in str(data.messages)
    assert json.loads(data.messages[-1]["content"])["to"] == "родитель недоступен"


@pytest.mark.parametrize("name", ["write_diary", "update_diary", "send_message", "search_memory"])
async def test_no_private_tools_for_groups(name, enabled):
    executor = ToolExecutor(AsyncMock(), AsyncMock(), "101", enabled.key.chat_id)
    response = await executor.execute_action({"action_type": name, "params": {"entry": "canary"}})
    assert response["status"] == "error" and "canary" not in str(response)
