"""Private-dialogue relationship rules, upgrade boundaries and sleep atomicity."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import sqlite3

import httpx
import pytest

from config import settings
from core import db
from core.llm import persona
from core.relationships import relationship_tier
from core.sleep import manager, relationships as reflection, state
from Mila_observatory.api import users


@pytest.mark.parametrize("score,count,key", [
    (-1, 15, "cold_stranger"), (-0.6, 15, "cold"), (-0.2, 14, "stranger"),
    (0.2, 15, "acquaintance"), (0.6, 0, "warm"), (0.61, 0, "friend"),
])
def test_auto_thresholds(score, count, key):
    assert relationship_tier(score, "auto", count).key == key


@pytest.fixture
def peer(sleep_env):
    peer_id = "user-1"
    db.ensure_chat_exists(peer_id)
    db.set_bot_user_id("self")
    return peer_id


async def test_history_threshold_and_pin_match_prompt_and_api(peer):
    for i in range(14):
        db.add_chunk(peer, peer, f"message {i}")
    db.add_chunk(peer, peer, "[media]", kind="photo")
    db.add_chunk(peer, "self", "reply")
    db.add_chunk(peer, peer, "  ")
    assert users._user_detail(peer).closeness == "stranger"
    db.add_chunk(peer, peer, "[media: alpha]", kind="photo")
    assert users._user_detail(peer).closeness == "acquaintance"
    name, prompt, _ = persona._get_profile_context(peer)
    assert prompt == persona.load_prompt("relationship/neutral").replace("{user_name}", name)
    for pin, key in [("partner", "friend"), ("colleague", "acquaintance"),
                     ("blocked", "cold_stranger"), ("auto", "acquaintance")]:
        result = await users.update_user(peer, users.UserUpdateRequest(relationship_type=pin))
        tier = relationship_tier(0, pin, 15)
        assert result.closeness == key == tier.key
        assert persona._get_profile_context(peer)[1] == persona.load_prompt(
            f"relationship/{tier.template}").replace("{user_name}", name)


def test_upgrade_preserves_pins_and_excludes_all_old_dialogue(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    monkeypatch.setattr(db, "DB_PATH", str(path))
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
            CREATE TABLE users(user_id TEXT PRIMARY KEY, user_name TEXT, preferred_name TEXT,
                relationship_type TEXT DEFAULT 'friend', sentiment REAL DEFAULT 0, appearance_description TEXT);
            INSERT INTO users(user_id) VALUES ('default'), ('restored');
            INSERT INTO users(user_id,relationship_type) VALUES ('pinned','colleague');
            CREATE TABLE user_attitude_history(id INTEGER PRIMARY KEY, user_id TEXT,
                sentiment REAL, relationship_type TEXT, changed_by TEXT, created_at TEXT);
            INSERT INTO user_attitude_history VALUES
                (1,'default',0.4,'friend','manual','2025-01-01'),
                (2,'restored',0,'colleague','manual','2025-01-01'),
                (3,'restored',0,'friend','manual','2025-02-01');
            CREATE TABLE chunks(chunk_id TEXT PRIMARY KEY, chat_id TEXT, user_id TEXT,
                content TEXT, type TEXT DEFAULT 'raw', faiss_id INTEGER, time_start TEXT);
            INSERT INTO chunks(chunk_id,chat_id,user_id,content) VALUES ('a','default','default','old');
        """)
    db.init_db()
    db.init_db()
    db.ensure_user_exists("new")
    assert {uid: db.get_user_info(uid)["relationship_type"]
            for uid in ("new", "default", "restored", "pinned")} == {
        "new": "auto", "default": "auto", "restored": "friend", "pinned": "colleague"}
    with closing(db.get_conn()) as conn:
        assert not conn.execute("SELECT * FROM relationship_pending").fetchall()
        conn.execute("INSERT INTO chunks(chunk_id,chat_id,user_id,content) VALUES ('b','new','new','new')")
        assert conn.execute("SELECT chunk_id FROM relationship_pending").fetchone()[0] == "b"


@pytest.fixture
def decision(monkeypatch):
    """Use the real request and response format with an in-memory HTTP transport."""
    monkeypatch.setattr(settings, "DECISION_MODEL", "test-decision")
    monkeypatch.setattr(settings, "DECISION_API_KEY", "dummy")
    monkeypatch.setattr(settings, "DECISION_API_BASE", "https://example.invalid")
    calls = []
    result = {"type": "choice", "choice": "closer"}

    def respond(request):
        assert request.url.path == "/decisions"
        data = json.loads(request.content)
        assert data["model"] == "test-decision"
        assert set(data["questions"]["relationship"]["criteria"]) == set(reflection.SIGNALS)
        calls.append(data["state"]["dialogue"])
        return httpx.Response(200, json={"answers": {"relationship": result}})

    client = httpx.AsyncClient
    monkeypatch.setattr(reflection.httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    return calls, result


async def test_sleep_retries_only_uncommitted_segment(sleep_env, peer, decision, monkeypatch):
    calls, result = decision
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(reflection, "now_local", lambda: now)
    db.add_chunk(peer, peer, "alpha")
    db.add_chunk(peer, "self", "beta")
    session = sleep_env.begin_sleep()
    await reflection.process_relationships(session)
    assert db.get_user_info(peer)["sentiment"] == 0
    await manager.rollback_all(session)
    session = sleep_env.begin_sleep()
    await reflection.process_relationships(session)
    assert calls[0] == calls[1] == [
        {"speaker": "Собеседник", "text": "alpha"}, {"speaker": "Мила", "text": "beta"}]
    db.add_chunk(peer, peer, "gamma")
    assert await manager.commit_all(session)
    assert db.get_user_info(peer)["sentiment"] == 0.1
    state.mark_staged_applied([r["id"] for r in sleep_env.staging(session)])
    assert db.get_user_info(peer)["sentiment"] == 0.1

    session = sleep_env.begin_sleep()
    await reflection.process_relationships(session)
    assert len(calls) == 2  # second sleep on the same night
    assert await manager.commit_all(session)
    now += timedelta(days=1)
    result["choice"] = "insufficient"
    session = sleep_env.begin_sleep()
    await reflection.process_relationships(session)
    assert calls[-1] == [{"speaker": "Собеседник", "text": "gamma"}]
    assert await manager.commit_all(session)
    points = (await users.get_attitude_history(peer, limit=10)).items
    assert [(p.sentiment, p.changed_by) for p in points] == [(0.1, "sleep")]
    with closing(db.get_conn()) as conn:
        assert conn.execute("SELECT count(*) FROM relationship_pending").fetchone()[0] == 0


async def test_invalid_decision_and_manual_edit_during_sleep(sleep_env, peer, decision):
    calls, result = decision
    db.add_chunk(peer, peer, "alpha")
    result["choice"] = "bad"
    session = sleep_env.begin_sleep()
    await reflection.process_relationships(session)
    assert await manager.commit_all(session)
    result["choice"] = "further"
    session = sleep_env.begin_sleep()
    await reflection.process_relationships(session)
    await users.update_user(peer, users.UserUpdateRequest(sentiment=0.8))
    assert await manager.commit_all(session)
    assert len(calls) == 2
    assert db.get_user_info(peer)["sentiment"] == 0.8
    assert [p.changed_by for p in (await users.get_attitude_history(peer, limit=5)).items] == ["manual"]


@pytest.mark.parametrize("initial,first,second", [(0.35, 0.25, 0.2), (-0.08, 0.0, 0.0)])
async def test_decay_accounts_for_each_complete_period_once(sleep_env, peer, monkeypatch, initial, first, second):
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    now = base
    monkeypatch.setattr(reflection, "now_local", lambda: now)
    db.add_chunk(peer, peer, "old")
    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE users SET sentiment=? WHERE user_id=?", (initial, peer))
        conn.execute("UPDATE chunks SET time_start=?", (base.isoformat(),))
    for day, expected in ((29, initial), (65, first), (89, first), (90, second)):
        now = base + timedelta(days=day)
        session = sleep_env.begin_sleep()
        await reflection.process_relationships(session)
        assert await manager.commit_all(session)
        assert db.get_user_info(peer)["sentiment"] == expected
    assert all(p.changed_by == "decay" for p in (await users.get_attitude_history(peer, limit=5)).items)


@pytest.mark.parametrize("old,signal,expected", [
    (0.6, "closer", 0.7), (-0.6, "further", -0.7), (0.98, "closer", 1), (-0.98, "further", -1),
])
async def test_signal_accumulates_with_bounds(sleep_env, peer, decision, old, signal, expected):
    decision[1]["choice"] = signal
    await users.update_user(peer, users.UserUpdateRequest(sentiment=old))
    db.add_chunk(peer, peer, "alpha")
    session = sleep_env.begin_sleep()
    await reflection.process_relationships(session)
    assert await manager.commit_all(session)
    detail = users._user_detail(peer)
    assert (detail.sentiment, detail.closeness) == (expected, relationship_tier(expected, "auto", 1).key)


async def test_failed_history_insert_keeps_sleep_segment_for_retry(sleep_env, peer, decision):
    db.add_chunk(peer, peer, "alpha")
    session = sleep_env.begin_sleep()
    await reflection.process_relationships(session)
    with closing(db.get_conn()) as conn:
        conn.execute("""CREATE TRIGGER reject_point BEFORE INSERT ON user_attitude_history
                        BEGIN SELECT RAISE(ABORT, 'history write failed'); END""")
    assert not await manager.commit_all(session)
    assert db.get_user_info(peer)["sentiment"] == 0
    assert state.get_staged_operations(session)
    with closing(db.get_conn()) as conn:
        assert conn.execute("SELECT count(*) FROM relationship_pending").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM relationship_progress").fetchone()[0] == 0
        conn.execute("DROP TRIGGER reject_point")
    await manager.recover_from_crash()
    session = sleep_env.begin_sleep()
    await reflection.process_relationships(session)
    assert await manager.commit_all(session)
    assert db.get_user_info(peer)["sentiment"] == 0.1


async def test_contact_during_sleep_cancels_staged_decay(sleep_env, peer, monkeypatch):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(reflection, "now_local", lambda: now)
    db.add_chunk(peer, peer, "old")
    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE users SET sentiment=0.5 WHERE user_id=?", (peer,))
        conn.execute("UPDATE chunks SET time_start=?", ((now - timedelta(days=31)).isoformat(),))
    session = sleep_env.begin_sleep()
    await reflection.process_relationships(session)
    assert [r["operation_type"] for r in state.get_staged_operations(session)] == ["decay"]
    db.add_chunk(peer, "self", "recent")
    assert await manager.commit_all(session)
    assert db.get_user_info(peer)["sentiment"] == 0.5
