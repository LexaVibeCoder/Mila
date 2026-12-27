"""Fact deduplication, manual review, and user filtering with synthetic memory."""

import asyncio
import json
from contextlib import ExitStack, closing
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from fastapi import FastAPI

from config import settings
from core import db
from core.memory import fact_review
from core.memory.indexer import MemoryIndexer
from core.memory.vector import VectorMemory
from core.sleep import manager, processes
from Mila_observatory.api import memory


class Verifier:
    def __init__(self, respond):
        self.respond = respond
        self.calls = []

    async def generate(self, *, messages, tools, **_):
        assert tools[0]["function"]["name"] == "submit_fact_review"
        payload = json.loads(messages[0]["content"])
        self.calls.append(payload)
        changes = self.respond(payload)
        return {"tool_calls": [SimpleNamespace(function=SimpleNamespace(
            name="submit_fact_review", arguments=json.dumps({"changes": changes}),
        ))]}


@pytest.mark.parametrize(("choice", "edits", "saved"), [
    ("duplicate", [], None),
    ("new", [], "beta and gamma"),
    ("partial", [{"id": "1", "content": "gamma"}], "gamma"),
    ("partial", [{"id": "1", "content": None}], None),
])
async def test_sleep_only_calls_night_verifier_for_partial_overlap(
    sleep_env, monkeypatch, choice, edits, saved,
):
    old = db.add_memory("user-1", "beta")
    db.ensure_user_exists("user-2")
    db.add_memory("user-2", "user-2 fact")
    decisions = []
    monkeypatch.setattr(settings, "DECISION_MODEL", "test-decision")
    monkeypatch.setattr(settings, "DECISION_API_KEY", "dummy")

    def respond(request):
        assert request.url.path == "/decisions"
        request_data = json.loads(request.content)
        decisions.append(request_data["state"])
        assert set(request_data["questions"]["fact_overlap"]["criteria"]) == {
            "duplicate", "new", "partial",
        }
        return httpx.Response(200, json={
            "answers": {"fact_overlap": {"type": "choice", "choice": choice}},
        })

    http_client = httpx.AsyncClient
    monkeypatch.setattr(fact_review.httpx, "AsyncClient", lambda **kwargs: http_client(
        transport=httpx.MockTransport(respond), **kwargs))
    verifier = Verifier(lambda _: edits)
    monkeypatch.setattr(processes, "_create_verifier_llm", lambda: verifier)

    session_id = sleep_env.begin_sleep()
    result = await sleep_env.stage_fact(session_id, content="beta and gamma")
    assert decisions == [{"candidate": "beta and gamma", "known": ["beta"]}]
    assert len(verifier.calls) == (1 if choice == "partial" else 0)
    if saved is None:
        assert "already exists" in result["content"]
        assert not sleep_env.staging(session_id)
    else:
        assert sleep_env.memory_count(saved) == 0
        assert json.loads(sleep_env.staging(session_id)[0]["payload"])["changes"][0]["content"] == saved
        await manager.rollback_all(session_id)
        assert sleep_env.memory_count(saved) == 0
    assert db.get_memory(old)["content"] == "beta"


@pytest.fixture
def indexer(sleep_env, monkeypatch):
    class Embedder:
        async def embed(self, texts):
            return np.ones((len(texts), 8), dtype=np.float32)

    text = VectorMemory(str(sleep_env.tmp_path / "text.index"), dim=8)
    chunks = VectorMemory(str(sleep_env.tmp_path / "chunk.index"), dim=8)
    index = MemoryIndexer(vector=text, chunk_vector=chunks, embedder=Embedder())
    monkeypatch.setattr(fact_review, "get_indexer", lambda: index)
    return index


async def test_manual_review_updates_vectors_and_compares_across_batches(indexer, monkeypatch):
    keeper, _ = await indexer.add_memory("user-1", "alpha")
    duplicate, _ = await indexer.add_memory("user-1", "alpha paraphrase")
    combined, _ = await indexer.add_memory("user-1", "beta and trivia", importance=0.8)
    separate, _ = await indexer.add_memory("user-2", "alpha")
    bookmark, _ = await indexer.add_memory("user-2", "saved link", memory_type="bookmark")
    monkeypatch.setattr(fact_review, "_BATCH_SIZE", 1)

    def respond(payload):
        item, = payload["редактируемые факты"]
        mode = payload["режим"]
        if item["text"] == "beta and trivia" and mode == "ревизия":
            return [{"id": item["id"], "content": "beta"}]
        if item["text"] == "alpha paraphrase" and mode == "сравнение":
            assert payload["опорные факты"] == ["alpha"]
            return [{"id": item["id"], "content": None}]
        return []

    verifier = Verifier(respond)
    assert await fact_review.review_stored_facts(verifier) == {
        "reviewed": 4, "removed": 1, "shortened": 1, "skipped": 0, "pending_index": 0,
    }
    assert db.get_memory(duplicate) is None
    shortened = db.get_memory(combined)
    assert (shortened["content"], shortened["importance"]) == ("beta", 0.8)
    assert shortened["faiss_id"] is not None
    assert indexer.vector.ids() == {db.get_memory(mem_id)["faiss_id"]
                                    for mem_id in (keeper, combined, separate, bookmark)}
    assert sum(call["режим"] == "сравнение" for call in verifier.calls) == 2


async def test_manual_review_skips_group_when_a_reference_changes(indexer):
    keeper, _ = await indexer.add_memory("user-1", "alpha")
    duplicate, _ = await indexer.add_memory("user-1", "alpha paraphrase")
    unrelated, _ = await indexer.add_memory("user-2", "beta trivia")

    def respond(payload):
        first = payload["редактируемые факты"][0]
        if first["text"] == "alpha":
            with closing(db.get_conn()) as conn, conn:
                conn.execute("UPDATE memories SET content='new alpha' WHERE mem_id=?", (keeper,))
            return [{"id": "2", "content": None}]
        return [{"id": "1", "content": None}]

    result = await fact_review.review_stored_facts(Verifier(respond))
    assert (result["removed"], result["skipped"]) == (1, 1)
    assert db.get_memory(duplicate) is not None
    assert db.get_memory(unrelated) is None


async def test_manual_review_applies_nothing_if_later_model_output_is_invalid(indexer):
    first, _ = await indexer.add_memory("user-1", "alpha trivia")
    await indexer.add_memory("user-2", "beta trivia")

    def respond(payload):
        item, = payload["редактируемые факты"]
        target = item["id"] if item["text"] == "alpha trivia" else "unknown"
        return [{"id": target, "content": None}]

    with pytest.raises(ValueError, match="Unexpected fact review ID"):
        await fact_review.review_stored_facts(Verifier(respond))
    assert db.get_memory(first) is not None


async def test_memory_api_filters_before_pagination_and_starts_background_review(sleep_env, monkeypatch):
    db.add_memory("user-1", "alpha 1")
    db.add_memory("user-1", "alpha 2")
    db.ensure_user_exists("user-2", "Beta")
    db.add_memory("user-2", "alpha 3")
    app = FastAPI()
    app.include_router(memory.router)
    started = asyncio.Event()
    release = asyncio.Event()

    async def review(_):
        started.set()
        await release.wait()
        return {"reviewed": 3, "removed": 0, "shortened": 1}

    monkeypatch.setattr(memory, "_create_verifier_llm", object)
    monkeypatch.setattr(memory, "review_stored_facts", review)
    monkeypatch.setattr(memory, "_review_status", memory.MemoryReviewStatus())
    monkeypatch.setattr(memory, "_review_task", None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://test.invalid") as client:
        groups = (await client.get("/api/memory/users")).json()
        assert [(g["user_id"], g["count"]) for g in groups] == [
            ("user-2", 1), ("user-1", 2),
        ]
        response = (await client.get("/api/memory", params={
            "user_id": "user-1", "query": "alpha", "page": 2, "limit": 1,
        })).json()
        assert response["total"] == 2
        assert [item["user_id"] for item in response["items"]] == ["user-1"]

        with ExitStack() as owner:
            assert manager.claim_sleep_owner(owner)
            assert (await client.post("/api/memory/review")).status_code == 409
        assert (await client.post("/api/memory/review")).status_code == 202
        try:
            await asyncio.wait_for(started.wait(), 1)
            assert (await client.get("/api/memory/review")).json()["status"] == "running"
            assert (await client.post("/api/memory/review")).status_code == 409
            with ExitStack() as owner:
                assert not manager.claim_sleep_owner(owner)
        finally:
            release.set()
            await memory._review_task
        assert (await client.get("/api/memory/review")).json()["shortened"] == 1
        with ExitStack() as owner:
            assert manager.claim_sleep_owner(owner)
