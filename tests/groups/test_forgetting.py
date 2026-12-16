"""Profile erasure is persistent across roster pages, replay, sleep and a later new contact."""
from dataclasses import replace
import time

import pytest

from core import db
from core.chat_activity import try_chat_lock
from core.chat_deletion import ChatDeletionConflict, delete_peer
from core.events import GroupEvent
from core.groups import audience, episodes, facts, forgetting, inbox, members, recall, summaries
from core.groups.policy import policy_for
from core.sleep import state


@pytest.fixture
def history(sleep_env, originals, enabled, database):
    db.ensure_user_exists("101", "actor-1")
    db.ensure_chat_exists("101")
    db.add_chunk("101", "101", "private marker")
    db.add_memory("101", "private detail", source_chat_id="101")
    a = originals(1, "alpha marker", author_name="actor-1")
    b = originals(2, "beta stays", author="102", parent_id="1", parent_author="101")
    originals(3, "quoted marker", author="103", parent_id="1", parent_author="101", quoted=True)
    originals(4, "other fact", author="104", at=5000)
    first, other = episodes.plan(database, enabled.key, night=True)
    with database:
        summary = summaries.Summary(items=[summaries.Finding(kind="topic", text="detail",
                                                           by="p1", evidence=["m1"])])
        assert summaries.publish(database, enabled, first, summary)
        one = facts.Candidate(subject_ref="p1", author_ref="p1", claim="alpha",
                              evidence_refs=["m1"], kind="fact", scope="author")
        mid = facts.publish(database, enabled, first, one, {})
        unrelated = facts.publish(database, enabled, other, one.model_copy(update={"claim": "other"}), {})
        database.execute("INSERT INTO group_vectors VALUES('-10','3','fact',?,1,'test',?)", (mid, b'xyz'))
    return a, b, mid, unrelated


async def test_forget_keep_foreign_replies_and_clean_start(history, enabled, database, bot):
    a, b, mid, unrelated = history
    search = recall.Recall()
    assert await search.find(audience.Audience(enabled), "facts", "alpha")
    assert delete_peer("101")
    assert not db.get_user_info("101")
    assert not db.get_memory(mid)
    assert db.get_memory(unrelated)
    assert not database.execute("SELECT 1 FROM chats WHERE chat_id='101'").fetchone()
    assert not database.execute("SELECT 1 FROM group_vectors").fetchone()
    assert not database.execute("SELECT 1 FROM group_episodes").fetchone()
    retained = [row[0] for row in database.execute("SELECT content FROM chunks WHERE chat_id='-10'")]
    assert set(retained) == {"beta stays", "quoted marker", "other fact"}
    assert not inbox.message(database, a.key, "3")
    assert not inbox.message(database, a.key, "2").parent_author
    assert {row.text for row in episodes.sources(database, a.key)} == {"beta stays", "other fact"}
    current = policy_for(a.key)
    assert not enabled.current()
    assert not await search.find(audience.Audience(current), "facts", "alpha")
    assert not await search.find(audience.Audience(current), "messages", "marker")
    with database:
        database.execute("DELETE FROM group_receipts")
        assert not inbox.accept(database, replace(a, message_id="11"))
        assert not inbox.accept(database, replace(b, message_id="12", quoted=True))
        assert not members.observe(database, "-10", members.Member("101", "before"), source="roster")
        assert not members.observe(database, "-10", members.Member("101", "before"), source="update")
    assert not db.get_user_info("101")
    mark = forgetting.cutoff(database, "101")
    assert set(mark.keys()) == {"marker", "through", "returned"}
    assert len(mark["marker"]) == 32 and not mark["returned"]
    with database:
        new = inbox.accept(database, GroupEvent(a.key, "21", "101", mark["through"]+5, "new line",
                                                author_name="actor-new"))
        assert members.observe_sender(database, new)
        assert not inbox.accept(database, replace(a, message_id="14"))
    person = db.get_user_info("101")
    assert person["user_name"] == "actor-new" and person["sentiment"] == 0
    assert not audience.private_continuation(database, "101")
    assert not database.execute("SELECT 1 FROM memories WHERE user_id='101'").fetchone()


def test_lock_and_snapshot_protect_forgetting(history, database, enabled, sleep_env):
    with try_chat_lock("-10"), pytest.raises(ChatDeletionConflict):
        delete_peer("101")
    assert db.get_user_info("101")
    sleep_env.begin_sleep()
    with pytest.raises(ChatDeletionConflict):
        delete_peer("101")
    state.set_state(state.SleepState.AWAKE)
    assert delete_peer("101")
    assert not forgetting.private_contact("101", 1)
    assert forgetting.private_contact("101", int(time.time())+5)
    assert not database.execute("SELECT 1 FROM group_night_cards").fetchone()
    sleep_env.begin_sleep()
    assert not database.execute("SELECT 1 FROM group_night_sources WHERE message_id IN ('1','3')").fetchone()
