"""Publish group results, progress and applied markers together. No live network calls."""
import json
import sqlite3
import time
from unittest.mock import AsyncMock

import numpy as np
import pytest

from config import settings
from core import db
from core.groups import audience, episodes, facts, inbox, indexing, models, plans, recall, reflection
from core.groups.policy import configure_group, policy_for
from core.sleep import manager, state


def responses(monkeypatch):
    ok = {"approved": [0]}
    summary = {"items": [{"kind": "decision", "by": "p1", "text": "alpha plan", "evidence": ["m1"]}]}
    claims = {"items": [{"subject_ref": "p1", "author_ref": "p1", "claim": "alpha fact",
                         "evidence_refs": ["m1"], "kind": "fact", "scope": "topic"}]}
    portrait = {"items": [{"subject": "p1", "text": "alpha portrait", "sources": ["c1"]}]}
    assessment = {"group_class": "unknown", "sufficient": False, "reason": "one day",
                  "evidence": [], "contradictions": [], "norms": []}
    call = AsyncMock(side_effect=[{"content": json.dumps(r)}
        for r in [summary, ok, claims, ok, portrait, ok, assessment]])
    monkeypatch.setattr(models, "complete", call)
    return call


async def prepare(sleep_env, originals, monkeypatch):
    originals(1, "alpha line", at=int(time.time())-10)
    calls = responses(monkeypatch)
    sid = sleep_env.begin_sleep()
    assert (await reflection.process(sid))[0]
    assert calls.await_count == 7
    return sid, [r["id"] for r in state.get_staged_operations(sid)]


async def test_commit_and_crash_after_applied(sleep_env, originals, database, enabled, monkeypatch):
    sid, ids = await prepare(sleep_env, originals, monkeypatch)
    assert not database.execute("SELECT 1 FROM group_items").fetchone()
    assert not db.get_memory("alpha")
    assert state.set_state(state.SleepState.COMMITTING, session_id=sid)
    state.mark_staged_applied(ids)
    assert not state.get_staged_operations(sid)
    await manager.recover_from_crash()
    state.mark_staged_applied(ids)
    assert state.get_state() == state.SleepState.AWAKE
    assert database.execute("SELECT count(*) FROM group_episodes").fetchone()[0] == 1
    assert database.execute("SELECT count(*) FROM group_items").fetchone()[0] == 3
    assert database.execute("SELECT count(*) FROM group_assessment").fetchone()[0] == 1
    assert database.execute("SELECT count(*) FROM group_progress").fetchone()[0] == 5
    assert not database.execute("SELECT 1 FROM group_night").fetchone()
    assert all(r[0] == "{}" for r in database.execute(
        "SELECT payload FROM sleep_transaction_staging WHERE target_table='group_reflection'"))
    assert not database.execute("SELECT 1 FROM group_index_jobs").fetchone()
    assert plans.current(database, enabled)[0]["body"] == "alpha plan"
    assert audience.visible(database, audience.Audience(enabled), "portrait", "101")[0]["body"] == "alpha portrait"
    sid = sleep_env.begin_sleep()
    call = AsyncMock()
    monkeypatch.setattr(models, "complete", call)
    await reflection.process(sid)
    assert not state.get_staged_operations(sid)
    call.assert_not_awaited()


async def test_crash_before_commit_rolls_back_even_after_inserts(sleep_env, originals, database, monkeypatch):
    sid, ids = await prepare(sleep_env, originals, monkeypatch)
    database.execute("""
        CREATE TRIGGER reject_apply BEFORE UPDATE OF applied ON sleep_transaction_staging
        BEGIN SELECT RAISE(ABORT,'crash'); END
    """)
    with pytest.raises(sqlite3.IntegrityError):
        state.mark_staged_applied(ids)
    for table in ("group_items", "group_episodes", "group_progress", "memories", "memory_evidence"):
        assert not database.execute(f"SELECT 1 FROM {table}").fetchone()
    assert len(state.get_staged_operations(sid)) == 2
    database.execute("DROP TRIGGER reject_apply")
    await manager.recover_from_crash()
    assert not state.get_staged_operations(sid)
    assert not database.execute("SELECT 1 FROM group_items").fetchone()


@pytest.mark.parametrize("change", ["manual", "delete", "edit", "permission"])
async def test_late_changes_skip_only_dependent_results(sleep_env, originals, database, enabled, monkeypatch, change):
    sid, _ = await prepare(sleep_env, originals, monkeypatch)
    with database:
        if change == "manual":
            database.execute("UPDATE users SET preferred_name='manual' WHERE user_id='101'")
        elif change == "delete":
            inbox.remove(database, "-10", "1")
        elif change == "edit":
            database.execute("UPDATE group_message_meta SET version=version+1")
        else:
            configure_group("-10", enabled.options)
    assert await manager.commit_all(sid)
    assert not database.execute("SELECT 1 FROM memories").fetchone()
    assert not database.execute("SELECT 1 FROM group_items WHERE kind='portrait'").fetchone()
    if change == "manual":
        assert db.get_user_info("101")["preferred_name"] == "manual"
        assert database.execute("SELECT 1 FROM group_episodes").fetchone()
        assert not database.execute("SELECT 1 FROM group_progress WHERE task='facts'").fetchone()
    else:
        assert not database.execute("SELECT 1 FROM group_progress").fetchone()


async def test_postcommit_lease_recovery_and_revocation(sleep_env, originals, database, enabled, monkeypatch):
    configure_group("-10", enabled.options.model_copy(update={"providers": ["night", "embeddings"]}))
    sid, _ = await prepare(sleep_env, originals, monkeypatch)
    assert await manager.commit_all(sid)
    assert database.execute("SELECT count(*) FROM group_index_jobs").fetchone()[0] == 3
    now = time.time()
    _, leased = indexing._claim(now)
    assert len(leased) == 3
    assert not await indexing.step(now=now+1)
    embed = AsyncMock(return_value=np.zeros((3, settings.EMBED_DIM), dtype=np.float32))
    monkeypatch.setattr(recall, "embed", embed)
    assert await indexing.step(now=now+70) == 3
    assert not database.execute("SELECT 1 FROM group_index_jobs").fetchone()
    assert database.execute("SELECT count(*) FROM group_vectors").fetchone()[0] == 3
    with database:
        src = database.execute("SELECT chunk_id,version FROM group_message_meta").fetchone()
        indexing.enqueue(database, policy_for(enabled.key), "message", *src)
        inbox.remove(database, "-10", "1")
    assert not await indexing.step()
    embed.assert_awaited_once()


async def test_exact_private_confirmation_only_merged_at_commit(sleep_env, originals, enabled, database):
    originals(1, "alpha")
    fragment, = episodes.plan(database, enabled.key, night=True)
    with database:
        candidate = facts.Candidate(subject_ref="p1", author_ref="p1", claim="alpha",
                                     evidence_refs=["m1"], kind="fact", scope="topic")
        mid = facts.publish(database, enabled, fragment, candidate, {})
    sid = sleep_env.begin_sleep()
    db.add_memory("101", "Alpha", mem_id="new")
    state.stage_operation(sid, "insert", "memories", "new", {"mem_id": "new"})
    assert not audience.allowed(database, audience.Audience(peer="101"), "fact", mid)
    assert await manager.commit_all(sid)
    assert database.execute("SELECT count(*) FROM memories WHERE user_id='101'").fetchone()[0] == 1
    assert audience.allowed(database, audience.Audience(enabled), "fact", "new")
    assert audience.allowed(database, audience.Audience(peer="101"), "fact", "new")
