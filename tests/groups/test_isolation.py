"""Private archive recovery and retrieval never promote group traffic."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np

from core import db
from core.memory import message_archive
from core.memory.indexer import MemoryIndexer
from core.memory.vector import VectorMemory
from core.sleep import state


async def test_private_index_rebuild_and_stale_vector(database, group, tmp_path):
    db.ensure_chat_exists("101")
    own = db.add_chunk("101", "101", "alpha")
    hidden = db.add_chunk(group.chat_id, "101", "beta")
    assert [r["chunk_id"] for r in db.get_pending_chunks()] == [own]
    assert db.count_indexable_chunks() == 1
    assert db.get_chunk(hidden) is None
    assert not db.get_recent_chunks(group.chat_id)
    embedder = SimpleNamespace(embed=AsyncMock(return_value=np.array([[1., 0.]], dtype=np.float32)))
    indexer = MemoryIndexer(
        vector=VectorMemory(str(tmp_path / "facts"), 2),
        chunk_vector=VectorMemory(str(tmp_path / "chunks"), 2),
        embedder=embedder,
    )
    assert not await indexer.index_chunk(hidden, force=True)
    embedder.embed.assert_not_called()
    assert (await indexer.rebuild_chunks())["count"] == 1
    embedder.embed.assert_awaited_once_with(["alpha"])

    db.update_chunk_faiss_id(hidden, 77)
    indexer.chunk_vector.add(np.array([[0., 1.]], dtype=np.float32), [77])
    assert not db.get_chunks_by_faiss_ids([77])
    assert not message_archive._read_hits(None, ids=[77])
    assert not message_archive._read_hits(None, query="beta", limit=10)
    assert not message_archive._read_hits(group.chat_id, query="beta", limit=10)
    rows = await message_archive.search_messages(indexer, None, "beta")
    assert [r["message_id"] for r in rows] == [own]
    indexer._sync_chunks()
    assert indexer.chunk_vector.ids() == db.get_all_chunk_faiss_ids() == {db.get_chunk(own)["faiss_id"]}


def test_night_and_media_backfill_skip_groups(database, group):
    state._ensure_sleep_tables()
    db.ensure_chat_exists("101")
    db.add_chunk("101", "101", "private")
    db.add_chunk(group.chat_id, "101", "beta", kind="photo", telegram_message_id=12)
    db.init_db()
    assert not database.execute("SELECT 1 FROM media_assets").fetchone()
    assert not message_archive._backfill_batch(group.chat_id, [{"kind": "text"}])
    assert db.get_all_chat_ids_from_chunks() == ["101"]
    for last in (None, "2001-01-01"):
        with database:
            database.execute("UPDATE sleep_state SET completed_at=?", (last,))
        assert state.get_active_dialogs_since_last_sleep() == ["101"]
        assert [r["chat_id"] for r in state.get_active_dialogs_detail()] == ["101"]


def test_group_activity_does_not_create_private_peers(database, group):
    from core.events import ConversationKey, GroupRoute
    from core.groups.schema import bind_route
    from core.needs.tracker import NeedsTracker
    from core.relationships import incoming_count

    with database:
        bind_route(database, GroupRoute(ConversationKey("-20"), "basic_group", "22"))
    db.ensure_user_exists("101")
    for chat in (group.chat_id, "-20"):
        db.add_chunk(chat, "101", "alpha")
    assert db.get_bot_user_id() is None
    db.set_bot_user_id("42")
    db.add_chunk(group.chat_id, "42", "beta")
    assert not db.get_chat_peer_id(group.chat_id, "42")
    assert not db.get_chats_by_last_activity()
    assert not db.get_available_chats()
    assert not db.get_global_last_activity()
    assert not db.resolve_chat_alias(group.chat_id)
    assert not db.resolve_chat_alias(db.get_chat_alias(group.chat_id))
    assert not database.execute("SELECT 1 FROM relationship_pending").fetchone()
    assert incoming_count(database, "101") == 0
    assert NeedsTracker._get_seconds_since_last_msg(None) == 86400
    db.ensure_chat_exists("101")
    db.add_chunk("101", "101", "private")
    assert incoming_count(database, "101") == 1
    assert [r["chat_id"] for r in db.get_available_chats()] == ["101"]
    assert [r["chat_id"] for r in db.get_chats_by_last_activity()] == ["101"]
    assert database.execute("SELECT count(*) FROM relationship_pending").fetchone()[0] == 1


async def test_private_tools_and_delivery_cannot_target_group(database, group):
    from core.delivery import deliver_messages
    from core.tools.executor import ToolExecutor

    executor = ToolExecutor(None, None, "101", group.chat_id)
    for params in ({}, {"chat_alias": db.get_chat_alias(group.chat_id)}, {"chat_id": group.chat_id}):
        assert executor._resolve_target(params, allow_default=True)[0] is None
    result = await deliver_messages(client=None, target=group.chat_id, bubbles=["alpha"], my_user_id="42")
    assert not result.ok and result.error == "invalid target"
