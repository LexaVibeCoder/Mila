"""A group clear, a private deletion and a peer erasure have distinct authority."""
from unittest.mock import Mock

import pytest

from core import chat_deletion, db
from core.events import ConversationKey, GroupRoute
from core.groups import audience, episodes, facts, plans, summaries
from core.groups.policy import GroupOptions, configure_group, policy_for
from core.groups.schema import bind_route


@pytest.fixture
def shared(sleep_env, originals, enabled, database):
    key = ConversationKey("-20", "3")
    with database:
        bind_route(database, GroupRoute(key, "forum", "78", "other", "topic", True))
    configure_group(key.chat_id, GroupOptions(mode="active", topics=["3"], providers=["night"]))
    other = policy_for(key)
    db.ensure_chat_exists("101")
    db.ensure_user_exists("101")
    db.add_chunk("101", "101", "private line")
    mid = db.add_memory("101", "alpha", source_chat_id="101")
    for policy in (enabled, other):
        originals(1, "alpha", key=policy.key)
        episode, = episodes.plan(database, policy.key, night=True)
        claim = facts.Candidate(subject_ref="p1", author_ref="p1", claim="alpha", evidence_refs=["m1"],
                                scope="topic", kind="fact")
        decision = summaries.Summary(items=[
            summaries.Finding(kind="decision", text="sample", by="p1", evidence=["m1"])])
        with database:
            assert facts.publish(database, policy, episode, claim, {}) == mid
            assert summaries.publish(database, policy, episode, decision)
            assert plans.publish(database, policy, episode, decision)
            database.execute("INSERT INTO group_index_jobs VALUES(?,?,'fact',?,1,'v',0,0)", (*policy.key.ids, mid))
    return mid, other


def test_clear_only_selected_group(shared, database, enabled):
    mid, other = shared
    assert chat_deletion.clear_group("-10")
    assert policy_for(enabled.key) is None
    assert not audience.allowed(database, audience.Audience(enabled), "fact", mid)
    assert audience.allowed(database, audience.Audience(peer="101"), "fact", mid)
    assert audience.allowed(database, audience.Audience(other), "fact", mid)
    assert len(plans.current(database, other)) == 1
    assert [r[0] for r in database.execute("SELECT content FROM private_chunks")] == ["private line"]
    for table in ("group_index_jobs", "group_episodes", "group_message_meta", "memory_evidence", "group_agenda"):
        assert not database.execute(f"SELECT 1 FROM {table} WHERE chat_id='-10'").fetchone()
        assert database.execute(f"SELECT 1 FROM {table} WHERE chat_id='-20'").fetchone()
    assert database.execute("SELECT count(*) FROM group_items").fetchone()[0] == 2
    assert not database.execute("PRAGMA foreign_key_check").fetchall()


def test_detach_private_then_remove_last_origin(shared, database, enabled):
    mid, other = shared
    assert chat_deletion.delete_chat("101", "101")
    assert not audience.allowed(database, audience.Audience(peer="101"), "fact", mid)
    assert audience.allowed(database, audience.Audience(other), "fact", mid)
    assert audience.allowed(database, audience.Audience(enabled), "fact", mid)
    assert chat_deletion.clear_group("-10")
    assert audience.allowed(database, audience.Audience(other), "fact", mid)
    assert chat_deletion.clear_group("-20")
    assert not db.get_memory(mid)
    assert not database.execute("SELECT 1 FROM group_items").fetchone()


def test_interrupted_cleanup_is_resumable(shared, database, enabled, monkeypatch):
    finish = chat_deletion._finish_cleanup
    monkeypatch.setattr(chat_deletion, "_finish_cleanup", Mock(side_effect=OSError()))
    with pytest.raises(chat_deletion.ChatCleanupError):
        chat_deletion.clear_group("-10")
    assert not database.execute("SELECT 1 FROM group_profiles WHERE chat_id='-10'").fetchone()
    assert policy_for(enabled.key) is None
    with pytest.raises(ValueError, match="pending"):
        configure_group("-10", enabled.options)
    monkeypatch.setattr(chat_deletion, "_finish_cleanup", finish)
    assert chat_deletion.clear_group("-10")
    assert not database.execute("SELECT 1 FROM chat_deletion_cleanup WHERE chat_id='-10'").fetchone()
    assert not chat_deletion.clear_group("-10")
