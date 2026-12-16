"""Stale SQL, cache and FAISS hits are only candidates. No forbidden text reaches ranking."""
from unittest.mock import AsyncMock

import faiss
import numpy as np
import pytest

from core import db
from core.groups import audience, inbox, recall
from core.groups.policy import GroupOptions, configure_group, policy_for


@pytest.fixture
def target(originals, enabled, database):
    configure_group("-10", GroupOptions(mode="active", topics=["3"], providers=["main", "reranker"]))
    event = originals(1, "alpha public")
    with database:
        database.execute("""
            INSERT INTO memories(mem_id,user_id,content,faiss_id,private_origin)
            VALUES('g','101','alpha open',301,0)
        """)
        audience.prove(database, "fact", "g", 1, event.key, [event.ref], scope="topic")
        database.execute("""
            INSERT INTO group_items(id,kind,subject,version,body,created,status)
            VALUES('p','portrait','101',1,'alpha portrait',1,'current')
        """)
        audience.prove(database, "portrait", "p", 1, event.key, [event.ref], scope="topic")
    db.add_memory("101", "alpha private-canary", faiss_id=300)
    return audience.Audience(policy_for(enabled.key))


@pytest.mark.parametrize("source", ["facts", "messages", "portraits"])
async def test_filter_before_rank_and_at_return(target, database, source):
    service = recall.Recall()
    ranker = AsyncMock()
    ranker.rerank.return_value = []
    hits = await service.find(target, source, "alpha", ranker=ranker)
    assert len(hits) == 1 and "canary" not in str(hits)
    assert "canary" not in str(ranker.rerank.call_args)
    assert "alpha" not in str(service.cache)

    async def revoke(query, docs):
        with database:
            inbox.remove(database, "-10", "1")
        return [(docs[0], 1)]

    ranker.rerank.side_effect = revoke
    assert await service.find(target, source, "alpha", ranker=ranker) == []
    assert await service.find(target, source, "alpha", ranker=ranker) == []
    assert ranker.rerank.await_count == 2


def test_private_index_does_not_consume_group_only_facts(target):
    assert [r["content"] for r in db.search_memories_by_faiss_ids([300, 301], shared=True)] == [
        "alpha private-canary"]
    assert [r["content"] for r in db.search_memories_like(None, "alpha", shared=True)] == [
        "alpha private-canary"]
    assert "alpha open" not in str(db.get_indexable_memories())


def test_expand_past_revoked_hits_and_check_source_version(target, database):
    ids = [(f"expired-{i}", 1) for i in range(10)] + [("g", 1)]
    index = faiss.IndexFlatL2(1)
    index.add(np.arange(11, dtype=np.float32).reshape(-1, 1))
    assert recall.expand(database, target, "fact", [0.0], index, ids) == ["g"]
    with database:
        database.execute("UPDATE memories SET content='edited' WHERE mem_id='g'")
    assert recall.expand(database, target, "fact", [0.0], index, ids) == []


async def test_cache_on_permission_change(target, database):
    service = recall.Recall()
    ranker = AsyncMock()
    ranker.rerank.return_value = []
    assert await service.find(target, "facts", "alpha", ranker=ranker)
    configure_group("-10", GroupOptions())
    assert not await service.find(target, "facts", "alpha", ranker=ranker)
    ranker.rerank.assert_awaited_once()


async def test_search_is_one_intermediate_action(invitation, originals, bot, database, monkeypatch):
    from core.groups import focus, models
    import json
    originals(1, "alpha available")
    focus.enter(bot.groups, bot.groups.notices.take())
    tool = {"type": "function", "function": {"name": "search_memory", "arguments": json.dumps(
        {"query": "alpha", "source": "messages"})}}
    request = AsyncMock(side_effect=[{"tool_calls": [tool]}, {"content": ""}])
    monkeypatch.setattr(models, "complete", request)
    assert await bot.groups.dialog.step() == 0
    assert request.await_count == 2
    messages, tools = request.await_args.args[:2]
    assert "search_memory" not in str(tools)
    assert "alpha available" in json.loads(messages[-1]["content"])["recall"][0]["text"]
