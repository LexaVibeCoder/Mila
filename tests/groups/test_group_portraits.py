"""Profile items depend on verified evidence, including unpublished same-night candidates."""
import json
from unittest.mock import AsyncMock

import pytest

from core.groups import audience, episodes, facts, inbox, models, portraits, summaries


@pytest.fixture
def fragment(originals, enabled, database):
    originals(1, "alpha fact")
    originals(2, "beta", parent_id="1", author="102")
    return episodes.plan(database, enabled.key, night=True)[0]


def candidate(**overrides):
    return facts.Candidate(**{"subject_ref": "p1", "author_ref": "p1", "claim": "alpha",
                              "evidence_refs": ["m1"], "kind": "fact", "scope": "author", **overrides})


def point(**overrides):
    return {"subject": "p1", "text": "alpha profile", "sources": ["c1"], **overrides}


def responses(monkeypatch, *items):
    call = AsyncMock(side_effect=[{"content": json.dumps({"items": items})},
                                 {"content": json.dumps({"approved": [0]})}])
    monkeypatch.setattr(models, "complete", call)
    return call


async def test_batch_uses_candidate_and_revokes_on_change(enabled, database, fragment, monkeypatch):
    empty = summaries.Summary(items=[])
    call = responses(monkeypatch, point(subject="p2"), point(sources=["f9"]), point())
    staged = await portraits.propose(enabled, fragment, empty, [candidate()])
    assert call.await_count == 2 and len(staged["items"]) == 1
    assert "alpha" in call.await_args_list[0].args[0][1]["content"]
    assert not database.execute("SELECT 1 FROM memories").fetchone()
    with database:
        assert not portraits.publish(database, enabled, fragment, staged, {}, {"101"})
        mid = facts.publish(database, enabled, fragment, candidate(), {})
        for _ in range(2):
            assert portraits.publish(database, enabled, fragment, staged, {"c1": mid}, {"101"})
    target = audience.Audience(enabled)
    row, = audience.visible(database, target, "portrait", "101")
    assert row["body"] == "alpha profile"
    assert not audience.visible(database, target, "portrait", "102")
    assert not audience.visible(database, audience.Audience(peer="101"), "portrait", "101")
    assert not audience.visible(database, target, "portrait", "101", now=10**10)
    with database:
        database.execute("UPDATE memories SET content='edited' WHERE mem_id=?", (mid,))
    assert not audience.allowed(database, target, "portrait", row["id"])


async def test_retry_uses_verified_inputs_only(enabled, database, fragment, monkeypatch):
    with database:
        facts.publish(database, enabled, fragment, candidate(), {})
    call = responses(monkeypatch, point(sources=["f1"]))
    staged = await portraits.propose(enabled, fragment, summaries.Summary(items=[]), [])
    assert "id" not in json.loads(call.await_args_list[0].args[0][1]["content"])["claims"]["f1"]
    with database:
        assert portraits.publish(database, enabled, fragment, staged, {}, {"101"})
    assert audience.visible(database, audience.Audience(enabled), "portrait", "101")
    with database:
        inbox.remove(database, "-10", "1")
    assert not audience.visible(database, audience.Audience(enabled), "portrait", "101")


async def test_manual_point_wins_and_unaffected_card_has_no_call(enabled, database, fragment, monkeypatch):
    summary = summaries.Summary(items=[summaries.Finding(kind="boundary", by="p1",
                                                        evidence=["m1"], text="alpha limit")])
    call = responses(monkeypatch, point(sources=["s1"]))
    packet = await portraits.propose(enabled, fragment, summary, [])
    with database:
        assert not portraits.publish(database, enabled, fragment, packet, {}, {"102"})
        assert portraits.publish(database, enabled, fragment, packet, {}, {"101"})
        database.execute("UPDATE group_items SET body='manual',manual=1 WHERE kind='portrait'")
    assert not (await portraits.propose(enabled, fragment, summary, [candidate()]))["items"]
    assert call.await_count == 2
    assert audience.visible(database, audience.Audience(enabled), "portrait", "101")[0]["body"] == "manual"


async def test_invalid_claims_or_empty_inputs_do_not_call_verifier(enabled, database, fragment, monkeypatch):
    request = AsyncMock()
    monkeypatch.setattr(models, "complete", request)
    assert not (await portraits.propose(enabled, fragment, summaries.Summary(items=[]), []))["items"]
    request.assert_not_awaited()
    items = portraits.inputs(database, enabled, fragment, summaries.Summary(items=[]), [candidate(claim="не alpha")])
    assert not portraits._verify(portraits.Point(**point()), items, fragment)
