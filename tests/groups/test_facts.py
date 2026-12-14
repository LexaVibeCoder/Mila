"""One fact per person and claim, one revocable proof per independent disclosure."""
import json
from unittest.mock import AsyncMock

import pytest

from core import db
from core.events import ConversationKey, GroupRoute
from core.groups import audience, episodes, facts, inbox, models
from core.groups.audience import Audience
from core.groups.policy import GroupOptions, configure_group, policy_for
from core.groups.schema import bind_route


def item(**overrides):
    return facts.Candidate(**{"subject_ref": "p1", "author_ref": "p1", "claim": "Снимает кино",
                              "evidence_refs": ["m1"], "kind": "fact", "scope": "author", **overrides})


def plan(database, policy):
    return episodes.plan(database, policy.key, night=True)[-1]


async def test_batch_and_separate_verification(originals, enabled, database, monkeypatch):
    originals(1, "Я снимаю кино", author_name="Саша")
    originals(2, "Я люблю чай", author="102", author_name="Саша", parent_id="1")
    episode = plan(database, enabled)
    second = item(subject_ref="p2", author_ref="p2", evidence_refs=["m2"], claim="Любит чай")
    candidates = [item(), item(subject_ref="p2"), item(evidence_refs=["m2"]), item(author_ref="ghost"),
                  item(evidence_refs=["invalid"]), second]
    call = AsyncMock(side_effect=[
        {"content": json.dumps({"items": [x.model_dump() for x in candidates]})},
        {"content": json.dumps({"approved": [1]})}])
    monkeypatch.setattr(models, "complete", call)
    approved = await facts.extract(enabled, episode, {})
    assert call.await_count == 2
    assert len(json.loads(call.await_args.args[0][-1]["content"])["candidates"]) == 2
    assert approved == [second]
    with database:
        uid = facts.publish(database, enabled, episode, second, {})
    assert uid and not audience.allowed(database, Audience(peer="101"), "fact", uid)
    assert audience.allowed(database, Audience(peer="102"), "fact", uid)


@pytest.mark.parametrize("overrides,text", [
    ({"quoted": True}, "Я снимаю кино"), ({"forwarded": True}, "Я снимаю кино"),
    ({"author": "42"}, "Я снимаю кино"), ({"automatic": True}, "Я снимаю кино"),
    ({}, "Я не снимаю кино"), ({}, "Я снимаю кино /s"), ({}, "По секрету, я снимаю кино")])
def test_unusable_sources(originals, enabled, database, overrides, text):
    originals(1, text, **overrides)
    assert not facts.validate(plan(database, enabled), item(), {})


def test_scopes_expiry_and_exact_match(originals, enabled, database):
    key = ConversationKey("-20", "3")
    with database:
        bind_route(database, GroupRoute(key, "forum", "78", "other", "topic", True))
    configure_group(key.chat_id, GroupOptions(mode="active", topics=["3"]))
    other = policy_for(key)
    originals(1, "Я снимаю кино")
    originals(2, "Я снимаю кино", key=key)
    first, second = plan(database, enabled), plan(database, other)
    candidate = item(valid_until="2090-10-01")
    with database:
        mid = facts.publish(database, enabled, first, candidate, {})
        assert mid and facts.publish(database, enabled, first, candidate, {}) == mid
        assert facts.publish(database, other, second, item(scope="topic", claim="снимает   Кино"), {}) == mid
    assert database.execute("SELECT count(*) FROM memory_evidence").fetchone()[0] == 2
    assert audience.allowed(database, Audience(peer="101"), "fact", mid)
    after = facts._expiry(candidate.valid_until)
    assert not audience.allowed(database, Audience(peer="101"), "fact", mid, now=after)
    assert not audience.allowed(database, Audience(enabled), "fact", mid, now=after)
    assert audience.allowed(database, Audience(other), "fact", mid, now=after)
    assert db.add_memory("101", "Снимает кино") == mid
    assert audience.allowed(database, Audience(peer="101"), "fact", mid, now=after)
    assert not audience.allowed(database, Audience(enabled), "fact", mid, now=after)


def test_correction_and_manual_override(originals, enabled, database):
    originals(1, "Я снимаю кино")
    with database:
        old = facts.publish(database, enabled, plan(database, enabled), item(), {})
    originals(2, "Я больше не снимаю кино", at=5000)
    segment = plan(database, enabled)
    prior = facts.snapshot(database, enabled, segment)
    new = item(kind="correction", claim="Больше не снимает кино", previous_ref="f1")
    with database:
        updated = facts.publish(database, enabled, segment, new, prior)
    assert updated and updated != old
    assert not audience.allowed(database, Audience(enabled), "fact", old)
    assert database.execute("SELECT replaces_id FROM memories WHERE mem_id=?", (updated,)).fetchone()[0] == old
    with database:
        database.execute("UPDATE memories SET content='Снимает кино' WHERE mem_id=?", (updated,))
        assert not facts.publish(database, enabled, segment, item(), {})
    assert not facts.snapshot(database, enabled, segment)


def test_source_changed_and_staged_private_rollback(originals, enabled, database):
    originals(1, "Я снимаю кино")
    episode = plan(database, enabled)
    with database:
        mid = facts.publish(database, enabled, episode, item(scope="topic"), {})
    assert db.add_memory("101", "Снимает кино", mem_id="staged") == "staged"
    db.delete_memory("staged")
    assert not audience.allowed(database, Audience(peer="101"), "fact", mid)
    with database:
        inbox.remove(database, "-10", "1")
        assert not facts.publish(database, enabled, episode, item(), {})
    assert not audience.allowed(database, Audience(enabled), "fact", mid)
