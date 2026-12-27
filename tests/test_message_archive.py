from contextlib import closing

import numpy as np
import pytest

from core import db
from core.context import buffer
from core.memory.indexer import MemoryIndexer
from core.memory.message_archive import backfill_archive, record_message, search_messages
from core.memory.vector import VectorMemory


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "mila.db"))
    monkeypatch.setattr(buffer, "CONTEXT_DB_PATH", str(tmp_path / "context.db"))
    monkeypatch.setattr(buffer, "count_tokens", lambda text: 1)
    db.init_db()


def test_telegram_identity_is_chat_scoped_and_enriches_existing_chunk(archive):
    chunk_id = record_message(
        "chat-1", "alpha message", role="assistant", user_id="user-1",
        telegram_message_id=17, created_at=1700000000,
    )
    duplicate = db.add_chunk(
        "chat-1", "user-1", "alpha message", telegram_message_id=17,
        role="assistant", llm_full_response="alpha trace", media_path="alpha path",
    )
    different = record_message("chat-2", "alpha message", role="user", telegram_message_id=17)

    assert duplicate == chunk_id
    assert different != chunk_id
    row = db.get_chunk(chunk_id)
    assert row["time_start"] == "2023-11-14T22:13:20+00:00"
    assert row["llm_full_response"] == "alpha trace"
    assert row["media_path"] == "alpha path"


def test_backfill_only_recovers_available_unlinked_originals(archive):
    db.ensure_chat_exists("chat-1")
    chunk_id = db.add_chunk("chat-1", "user-1", "alpha historical message")
    buffer.push_message("chat-1", "alpha historical message", source_chunk_id=chunk_id)
    buffer.push_message("chat-1", "alpha orphan original", role="assistant")
    buffer.push_summary("chat-1", "alpha generated summary")
    buffer.push_message("31", "beta buffer-only original")

    assert backfill_archive() == 2
    assert backfill_archive() == 0
    with closing(db.get_conn()) as conn:
        chunks = conn.execute("SELECT content FROM chunks ORDER BY rowid").fetchall()
    assert {r["content"] for r in chunks} == {
        "alpha historical message", "alpha orphan original", "beta buffer-only original",
    }


class FakeEmbeddings:
    async def embed(self, texts):
        return np.array([[0, 0] if "alpha" in text else [5, 5] for text in texts], dtype="f")


@pytest.mark.asyncio
async def test_semantic_search_reuses_durable_index_and_scopes_matches(archive, tmp_path):
    def indexer():
        return MemoryIndexer(
            vector=VectorMemory(str(tmp_path / "facts.index"), dim=2),
            chunk_vector=VectorMemory(str(tmp_path / "chunks.index"), dim=2),
            embedder=FakeEmbeddings(),
        )

    far_id = record_message("chat-1", "beta message", role="assistant", telegram_message_id=1)
    near_id = record_message("chat-2", "alpha message", role="user", telegram_message_id=1)
    first_process = indexer()
    assert (await first_process.reindex_pending())["chunks"] == 2

    fresh_process = indexer()
    global_hits = await search_messages(fresh_process, None, "alpha search")
    assert [hit["message_id"] for hit in global_hits] == [near_id, far_id]
    assert global_hits[0]["source"] == "telegram"
    assert global_hits[0]["role"] == "user"
    assert global_hits[0]["telegram_message_id"] == "1"
    scoped = await search_messages(fresh_process, "chat-1", "alpha search")
    assert [hit["message_id"] for hit in scoped] == [far_id]


@pytest.mark.asyncio
async def test_keyword_fallback_sees_unindexed_originals_in_requested_chat(archive):
    class UnavailableIndexer:
        async def _embed_one(self, query):
            raise RuntimeError

    db.ensure_chat_exists("chat-1")
    db.ensure_chat_exists("chat-2")
    db.set_bot_user_id("user-1")
    db.ensure_user_exists("user-1", "Alpha")
    expected = db.add_chunk("chat-1", "user-1", "Альфа сообщение", type=None)
    db.add_chunk("chat-2", "user-1", "Альфа сообщение")
    db.add_chunk("chat-1", "user-1", "Альфа фрагмент", type="summary")
    db.add_chunk("chat-1", "test-user:alpha", "Альфа из тестового чата")
    results = await search_messages(UnavailableIndexer(), "chat-1", "АЛЬФА")

    assert [row["message_id"] for row in results] == [expected]
    assert results[0]["source"] == "legacy_chunk"
    assert results[0]["role"] == "assistant"
    assert results[0]["user_name"] == "Alpha"
    assert results[0]["score"] is None



async def test_exact_unindexed_original_not_drowned_by_full_semantic_page(archive,tmp_path):
    idx=MemoryIndexer(VectorMemory(str(tmp_path/"facts"),dim=2),
                      VectorMemory(str(tmp_path/"archive"),dim=2),FakeEmbeddings())
    for i in range(10):
        record_message("chat-1",f"filler {i}",role="user",telegram_message_id=i+1)
    assert (await idx.reindex_pending())["chunks"]==10
    cid=record_message("chat-1","new marker",role="user",telegram_message_id=42)
    hits=await search_messages(idx,"chat-1","new marker",limit=10)
    assert len(hits)==10 and hits[0]["message_id"]==cid
