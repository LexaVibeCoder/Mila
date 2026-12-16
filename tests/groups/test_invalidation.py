"""Archival expiry can retain narrow proofs. An explicit deletion always revokes them."""
from dataclasses import replace
import time

import faiss
import numpy as np
from pytdbot import types as td

from core import db
from core.groups import archive, audience, episodes, facts, inbox, invalidation, plans, recall, summaries


def publish(originals, database, enabled, *, private=False):
    a = originals(1, "alpha marker")
    b = originals(2, "beta", parent_id="1")
    if private:
        db.add_memory("101", "alpha marker")
    fragment, = episodes.plan(database, enabled.key, night=True)
    summary = summaries.Summary(items=[
        summaries.Finding(kind="decision", text="alpha marker", by="p1", evidence=["m1"])])
    claim = facts.Candidate(subject_ref="p1", author_ref="p1", claim="alpha marker",
                            evidence_refs=["m1"], kind="fact", scope="author")
    with database:
        assert summaries.publish(database, enabled, fragment, summary)
        assert plans.publish(database, enabled, fragment, summary)
        mid = facts.publish(database, enabled, fragment, claim, {})
        database.execute("INSERT INTO group_vectors VALUES('-10','3','fact',?,1,'test',?)", (mid, b'xyz'))
        database.execute("INSERT INTO group_index_jobs VALUES('-10','3','fact',?,1,'v',0,0)", (mid,))
    return a, b, mid


async def test_group_only_explicit_delete_invalidates_every_path(originals, enabled, database, bot):
    a, b, mid = publish(originals, database, enabled)
    target = audience.Audience(enabled)
    search = recall.Recall()
    assert await search.find(target, "facts", "alpha")
    index = faiss.IndexFlatL2(1)
    index.add(np.array([[0.]], dtype=np.float32))
    with database:
        database.execute("DELETE FROM group_inbox")
    bot.groups.delete(td.UpdateDeleteMessages(chat_id=-10, message_ids=[1], is_permanent=True))
    assert not await search.find(target, "facts", "alpha")
    assert not recall.expand(database, target, "fact", [0.], index, [(mid, 1)])
    assert not plans.current(database, enabled)
    for table in ("group_vectors", "group_index_jobs", "group_items", "group_episodes", "memory_evidence"):
        assert not database.execute(f"SELECT 1 FROM {table}").fetchone()
    assert not database.execute("SELECT 1 FROM chunks WHERE content LIKE '%marker%'").fetchone()
    remaining, = episodes.plan(database, enabled.key, night=True)
    assert remaining.rows[0].ref == b.ref


def test_private_confirmation_survives_group_removal(originals, enabled, database):
    a, _, mid = publish(originals, database, enabled, private=True)
    with database:
        inbox.remove(database, "-10", a.message_id)
    assert audience.allowed(database, audience.Audience(peer="101"), "fact", mid)
    assert not audience.allowed(database, audience.Audience(enabled), "fact", mid)


def test_archived_edit_removes_old_and_waits_for_display(originals, enabled, database, bot):
    a, b, mid = publish(originals, database, enabled)
    with database:
        database.execute("DELETE FROM group_inbox")
    bot.groups.edit(td.UpdateMessageContent(chat_id=-10, message_id=1,
                    new_content=td.MessageText(text=td.FormattedText(text="new"))))
    assert not audience.allowed(database, audience.Audience(enabled), "fact", mid)
    assert not database.execute("SELECT 1 FROM chunks WHERE content IN ('new','alpha marker')").fetchone()
    updated = inbox.message(database, a.key, "1")
    assert updated.version > a.version and updated.body == "new"
    with database:
        database.execute("BEGIN IMMEDIATE")
        archive.save(database, updated, bot.me)
    assert {s.text for s in episodes.sources(database, a.key)} == {"new", "beta"}


def test_planned_expiry_is_bounded_and_late_deletion_wins(originals, enabled, database, bot):
    a, b, mid = publish(originals, database, enabled)
    now = time.time()
    with database:
        database.execute("UPDATE group_message_meta SET shown=0")
        inbox.hold(database, [b], "protected", now+10, priority=3)
        assert invalidation.prune(database, now=now) == 1
    assert not audience.source(database, a.key, *a.ref)
    assert audience.source(database, b.key, *b.ref)
    proof = database.execute("SELECT * FROM memory_evidence WHERE item_id=?", (mid,)).fetchone()
    assert proof["retained"] and proof["valid_until"] <= now+30*86400
    assert audience.allowed(database, audience.Audience(enabled), "fact", mid, now=now)
    assert not audience.allowed(database, audience.Audience(enabled), "fact", mid, now=now+31*86400)
    bot.groups.delete(td.UpdateDeleteMessages(chat_id=-10, message_ids=[1], is_permanent=True))
    assert not audience.allowed(database, audience.Audience(enabled), "fact", mid)
    assert not database.execute("SELECT 1 FROM memory_evidence WHERE message_id='1'").fetchone()


def test_revoke_entire_multi_source_but_keep_independent_proof(originals, enabled, database):
    a, b, mid = publish(originals, database, enabled)
    c = originals(3)
    with database:
        database.execute("DELETE FROM memory_evidence WHERE item_id=?", (mid,))
        audience.prove(database, "fact", mid, 1, a.key, [a.ref, b.ref], scope="author")
        audience.prove(database, "fact", mid, 1, a.key, [c.ref], scope="topic")
        inbox.accept(database, replace(b, text="changed", version=1))
    assert audience.allowed(database, audience.Audience(enabled), "fact", mid)
    assert not audience.allowed(database, audience.Audience(peer="101"), "fact", mid)
    assert [r[0] for r in database.execute("SELECT message_id FROM memory_evidence WHERE item_id=?", (mid,))] == ["3"]
