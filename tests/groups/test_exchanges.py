"""Private and group dialogue feed exactly one versioned relationship signal."""
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from core import db
from core.events import ConversationKey
from core.groups import budget, exchanges, inbox
from core.groups.policy import GroupOptions, Limits, configure_group, policy_for
from core.relationships import incoming_count
from core.sleep import relationships, state


def acknowledge(conn, policy, mid):
    with conn:
        conn.execute("UPDATE group_message_meta SET turn_id=? WHERE message_id=? AND outgoing",
                     (f"turn-{mid}", str(mid)))
        exchanges.observe(conn, policy.key, str(mid))


@pytest.fixture
def decision(database, monkeypatch):
    db.set_bot_user_id("42")
    monkeypatch.setattr(relationships, "decision_model_config", lambda: {"model": "dummy"})
    call = AsyncMock(return_value="closer")
    monkeypatch.setattr(relationships, "_assess", call)
    return call


def test_background_and_unanswered_do_not_count(originals, enabled, database):
    for mid in range(1, 202):
        originals(mid, "background")
    originals(202, "direct", mentions=("42",))
    originals(203, "other device", author="42", parent_id="202")
    assert incoming_count(database, "101") == 0
    acknowledge(database, enabled, 203)
    acknowledge(database, enabled, 203)
    assert incoming_count(database, "101") == 1
    originals(204, "answer", author="102", parent_id="203")
    assert incoming_count(database, "102") == 1
    assert relationships._decay_anchor(database, "102") == datetime.fromtimestamp(204, timezone.utc)
    with database:
        inbox.remove(database, "-10", "203")
    assert incoming_count(database, "101") == incoming_count(database, "102") == 0


def test_only_unambiguous_plain_answers_count(originals, enabled, database):
    originals(1, "direct", mentions=("42",))
    originals(2, "reply", author="42")
    acknowledge(database, enabled, 2)
    assert incoming_count(database, "101") == 1
    originals(3, "direct", mentions=("42",))
    originals(4, "other", author="102")
    originals(5, "uncertain", author="42")
    acknowledge(database, enabled, 5)
    assert incoming_count(database, "101") == 1
    assert incoming_count(database, "102") == 0


def test_only_explicit_parent_is_context_and_is_versioned(originals, enabled, database):
    originals(1, "other", author="102")
    originals(2, "question", parent_id="1")
    originals(3, "reply", author="42", parent_id="2")
    acknowledge(database, enabled, 3)
    lines, refs, _ = exchanges.collect(database, "101", through=3)
    assert lines[0]["speaker"] == "Третье лицо" and lines[0]["context_only"]
    assert exchanges.valid(database, "101", refs)
    with database:
        inbox.remove(database, "-10", "1")
    assert not exchanges.valid(database, "101", refs)


def commit(sid):
    rows = state.get_staged_operations(sid)
    assert rows
    state.mark_staged_applied([r["id"] for r in rows])


async def test_combined_decision_one_signal(originals, enabled, database, decision):
    db.ensure_chat_exists("101")
    db.add_chunk("101", "101", "private line")
    originals(1, "other speaker", author="102")
    originals(2, "direct")
    originals(3, "reply", author="42", parent_id="2")
    acknowledge(database, enabled, 3)
    assert incoming_count(database, "101") == 2
    for _ in range(2):
        await relationships.process_relationships("sid")
    assert decision.await_count == 2
    assert decision.await_args.args[1] == [
        {"speaker": "Собеседник", "place": "private", "text": "private line"},
        {"speaker": "Собеседник", "place": "group-1", "text": "direct"},
        {"speaker": "Мила", "place": "group-1", "text": "reply"}]
    commit("sid")
    assert db.get_user_info("101")["sentiment"] == .1
    assert database.execute("SELECT assessed FROM group_exchanges").fetchone()[0]
    await relationships.process_relationships("next")
    assert decision.await_count == 2


@pytest.mark.parametrize("change", ["source", "manual", "revoke", "block", "none"])
async def test_no_dm_needed_and_revalidate(originals, enabled, database, decision, change):
    originals(1)
    originals(2, "reply", author="42", parent_id="1")
    acknowledge(database, enabled, 2)
    await relationships.process_relationships("night")
    decision.assert_awaited_once()
    with database:
        if change == "source":
            database.execute("UPDATE group_message_meta SET version=2 WHERE message_id='1'")
        elif change == "manual":
            database.execute("UPDATE users SET sentiment=.5 WHERE user_id='101'")
            db.record_attitude(database, "101", .5, "auto", "manual")
        elif change == "revoke":
            configure_group("-10", GroupOptions())
        elif change == "block":
            database.execute("UPDATE users SET relationship_type='blocked' WHERE user_id='101'")
    commit("night")
    assert db.get_user_info("101")["sentiment"] == {"manual": .5, "none": .1}.get(change, 0)
    assert not database.execute("SELECT 1 FROM chats WHERE chat_id='101'").fetchone()


async def test_shared_budget_is_atomic_and_cost_counted_once(enabled, database):
    other = ConversationKey("-20", "3")
    configure_group("-20", GroupOptions(mode="active", topics=["3"], providers=["night"], limits=Limits(night=0)))

    async def request(usage):
        usage({"input_tokens": 13, "output_tokens": 5, "cost": .001})
        return "ok"

    with pytest.raises(budget.CallDenied, match="budget_exhausted"):
        await budget.call(enabled, "night", request, additional=[policy_for(other)], interactive=False)
    assert not database.execute("SELECT 1 FROM group_calls").fetchone()
    configure_group("-20", GroupOptions(mode="active", topics=["3"], providers=["night"]))
    await budget.call(enabled, "night", request, additional=[policy_for(other)], interactive=False)
    assert tuple(database.execute("""
        SELECT count(*),sum(input_tokens),sum(output_tokens),sum(cost) FROM group_calls
    """).fetchone()) == (2, 13, 5, .001)
