"""Verification includes originals. Coverage and output commit together or neither does."""
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from core.groups import episodes, inbox, models, summaries


@pytest.fixture
def episode(originals, database, enabled):
    originals(1, "alpha")
    originals(2, "не приду завтра", author="102", parent_id="1")
    return episodes.plan(database, enabled.key, night=True)[0]


def finding(**kwargs):
    return {"kind": "rejected", "by": "p2", "text": "не приду", "evidence": ["m2"], "date": None, **kwargs}


def response(data):
    return {"content": json.dumps(data)}


@pytest.mark.parametrize("item", [
    finding(by="p1"), finding(by="p9"), finding(evidence=["m9"]), finding(date="2031-02-01"),
    finding(kind="decision", text="приду"), finding(kind="mila_role")])
def test_bad_provenance_date_or_negation(episode, item):
    with pytest.raises(ValueError):
        summaries.check(episode, summaries.Summary(items=[item]))


async def test_two_requests_and_atomic_exact_coverage(episode, enabled, database, monkeypatch):
    request = AsyncMock(side_effect=[response({"items": [finding()]}), response({"approved": [0]})])
    monkeypatch.setattr(models, "complete", request)
    assert await summaries.compress(enabled, episode)
    assert request.await_count == 2
    verification = json.loads(request.await_args.args[0][-1]["content"])
    assert verification["originals"]["messages"][1]["text"] == "не приду завтра"
    assert database.execute("SELECT count(*) FROM group_episode_sources WHERE covered=1").fetchone()[0] == 2
    assert database.execute("SELECT count(*) FROM chunks").fetchone()[0] == 2
    assert database.execute("SELECT count(*) FROM group_items").fetchone()[0] == 1
    assert episodes.stored(database, episode.id) == episode
    assert episodes.plan(database, enabled.key, night=True) == []
    with database:
        assert summaries.publish(database, enabled, episode, summaries.Summary(items=[finding()]))
    assert database.execute("SELECT count(*) FROM group_items").fetchone()[0] == 1


async def test_failure_leaves_hot_and_retries(episode, enabled, database, monkeypatch):
    monkeypatch.setattr(models, "complete", AsyncMock(side_effect=[
        response({"items": [finding()]}), response({"approved": []})]))
    assert not await summaries.compress(enabled, episode)
    assert episodes.plan(database, enabled.key, night=True) == [episode]
    assert not database.execute("SELECT 1 FROM group_items").fetchone()
    assert database.execute("SELECT reason FROM group_episode_retry").fetchone()[0] == "verification_failed"


def test_changed_during_analysis_and_empty_noise(enabled, database, episode, originals):
    with database:
        inbox.remove(database, "-10", "2")
        assert not summaries.publish(database, enabled, episode, summaries.Summary(items=[finding()]))
    assert not database.execute("SELECT 1 FROM group_episode_sources").fetchone()
    noise = episodes.plan(database, enabled.key, night=True)[0]
    with database:
        assert summaries.publish(database, enabled, noise, summaries.Summary(items=[]))
    assert not database.execute("SELECT 1 FROM group_items").fetchone()
    assert not episodes.plan(database, enabled.key, night=True)
