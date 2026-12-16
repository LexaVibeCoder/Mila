"""The sleep snapshot bounds both read order and revisions, independent of private workers."""
import json
from unittest.mock import AsyncMock

from core.groups import budget, episodes, facts, reflection, summaries
from core.groups.policy import GroupOptions, configure_group
from core.sleep import state


def start(sid="night"):
    assert state.set_state(state.SleepState.SLEEPING, session_id=sid)
    return sid


def test_freeze_is_exact_and_private_workers_cannot_select_group(originals, database, enabled):
    originals(10, "before")
    originals(11, "changed", at=5000)
    sid = start()
    originals(2, "late", at=1)
    with database:
        database.execute("UPDATE group_message_meta SET version=2 WHERE message_id='11'")
    work = reflection._work(database, sid)
    assert [r["rows"] for r in work] == [[["10", 0]]]
    assert reflection.restore(database, sid, work[0])[1].rows[0].text == "before"
    assert not state.get_active_dialogs_detail()
    assert not state.get_active_dialogs_since_last_sleep()
    assert not state.set_state(state.SleepState.SLEEPING, session_id="other")
    assert not reflection._work(database, "other")
    state.set_state(state.SleepState.AWAKE)
    assert not database.execute("SELECT 1 FROM group_night_sources").fetchone()
    work = reflection._work(database, start("next"))
    assert sorted(x[0] for r in work for x in r["rows"]) == ["10", "11", "2"]


def test_snapshot_card_and_policy_versions(originals, database, enabled):
    originals(1)
    sid = start()
    work = reflection._work(database, sid)
    assert reflection.current_card(database, sid, "101")
    with database:
        database.execute("UPDATE users SET preferred_name='updated' WHERE user_id='101'")
    assert not reflection.current_card(database, sid, "101")
    configure_group("-10", GroupOptions(mode="active", topics=["3"], providers=["night"]))
    assert not reflection.restore(database, sid, work[0])
    assert not reflection._work(database, sid)


async def test_failure_does_not_skip_other_operations(originals, database, monkeypatch):
    originals(1, "source-one")
    originals(2, "source-two", at=5000)
    sid = start()
    monkeypatch.setattr(summaries, "extract", AsyncMock(side_effect=[
        budget.CallDenied("timeout"), summaries.Summary(items=[])]))
    monkeypatch.setattr(facts, "extract", AsyncMock(side_effect=[
        [], budget.CallDenied("budget_exhausted")]))
    ok, _ = await reflection.process(sid)
    assert ok
    staged = state.get_staged_operations(sid)
    a, b = [json.loads(r["payload"]) for r in staged]
    assert a["fragment"]["rows"] == [["1", 0]] and "summary" not in a and a["facts"] == []
    assert b["fragment"]["rows"] == [["2", 0]] and "facts" not in b and "summary" in b
    assert "source-one" not in str(staged) and "source-two" not in str(staged)
    for table in ("group_episodes", "group_items", "group_progress"):
        assert not database.execute(f"SELECT 1 FROM {table}").fetchone()


async def test_published_summary_reused_and_progress_has_holes(originals, enabled, database, monkeypatch):
    originals(1)
    first, = episodes.plan(database, enabled.key, night=True)
    with database:
        summaries.publish(database, enabled, first, summaries.Summary(items=[]))
        reflection.finish(database, enabled.key, "facts", first.id, 1)
    originals(2)
    sid = start()
    summary = AsyncMock(return_value=summaries.Summary(items=[]))
    claims = AsyncMock(return_value=[])
    monkeypatch.setattr(summaries, "extract", summary)
    monkeypatch.setattr(facts, "extract", claims)
    assert (await reflection.process(sid))[0]
    assert summary.await_count == claims.await_count == 1
    assert summary.await_args.args[1].rows[0].mid == "2"
    assert not reflection.done(database, enabled.key, "facts", first.id, 2)
    assert not reflection.done(database, enabled.key, "plans", first.id, 1)


async def test_off_no_processing_even_for_archived_rows(originals, database, monkeypatch):
    originals(1)
    configure_group("-10", GroupOptions(mode="off"))
    sid = start()
    request = AsyncMock()
    monkeypatch.setattr(summaries, "extract", request)
    assert (await reflection.process(sid))[0]
    request.assert_not_awaited()
    assert not state.get_staged_operations(sid)
