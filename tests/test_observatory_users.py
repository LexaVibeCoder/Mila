"""Observatory peer profiles and local chat deletion."""

import json
import sqlite3
from contextlib import closing

import numpy as np
import pytest
from fastapi import HTTPException

import core.db as db
from Mila_observatory.api import users as users_api
from core import chat_deletion
from core.chat_activity import try_chat_lock
from core.context import buffer
from core.diary.manager import add_diary_entry
from core.memory.indexer import MemoryIndexer
from core.memory.vector import VectorMemory
from core.presence import get_presence


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "mila.db"))
    monkeypatch.setattr(buffer, "CONTEXT_DB_PATH", str(tmp_path / "context_buffer.db"))
    monkeypatch.setattr(buffer, "count_tokens", lambda text: len(text))
    db.init_db()

    # A real peer and a chat with both sides of the dialog.
    db.ensure_chat_exists("chat-1", "Alpha")
    db.ensure_user_exists("user-1", "Alpha")
    db.add_chunk("chat-1", "user-1", "hello")

    # Mila's own outgoing bubbles are stored with her sender id.
    db.ensure_user_exists("bot-1", "Mila")
    db.add_chunk("chat-1", "bot-1", "hi from Mila")
    db.ensure_chat_exists("chat-2", "Beta")
    db.add_chunk("chat-2", "bot-1", "hi in another chat")
    db.set_bot_user_id("bot-1")

    # A row left behind by an old rollback: no data, no manually set name.
    db.ensure_user_exists("ghost-1")
    return tmp_path


@pytest.mark.asyncio
async def test_list_users_hides_mila_and_empty_ghosts(seeded):
    result = await users_api.list_users(search=None, sort="last_activity")

    ids = {item.user_id for item in result.items}
    assert ids == {"user-1"}
    assert result.total == 1


def test_user_detail_rejects_mila(seeded):
    with pytest.raises(HTTPException) as exc:
        users_api._user_detail("bot-1")
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_list_users_keeps_named_profile_without_messages(seeded):
    db.ensure_user_exists("user-2", "Beta")

    result = await users_api.list_users(search=None, sort="last_activity")

    ids = {item.user_id for item in result.items}
    assert ids == {"user-1", "user-2"}


async def test_outgoing_only_chat_can_be_deleted(seeded):
    db.ensure_chat_exists("101", "Alpha chat")
    db.add_chunk("101", "bot-1", "alpha reply")
    result = await users_api.list_users(search=None, sort="last_activity")
    assert {item.user_id for item in result.items} == {"user-1", "101"}
    profile = users_api._user_detail("101")
    assert profile.display_name == "Alpha chat"
    assert [chat.chat_id for chat in profile.chats] == ["101"]
    assert await users_api.delete_user_chat("101", "101") == {"success": True}
    result = await users_api.list_users(search=None, sort="last_activity")
    assert {item.user_id for item in result.items} == {"user-1"}


async def test_profile_and_history_change_together(seeded):
    with closing(db.get_conn()) as conn:
        conn.execute("""
            CREATE TRIGGER reject_point BEFORE INSERT ON user_attitude_history
            BEGIN SELECT RAISE(ABORT, 'history write failed'); END
        """)
    request = users_api.UserUpdateRequest(sentiment=0.4)
    with pytest.raises(sqlite3.IntegrityError, match="history write failed"):
        await users_api.update_user("user-1", request)
    assert db.get_user_info("user-1")["sentiment"] == 0


async def test_history_returns_recent_window_in_time_order(seeded):
    for sentiment in (0.1, 0.2, 0.3):
        await users_api.update_user("user-1", users_api.UserUpdateRequest(sentiment=sentiment))
    history = await users_api.get_attitude_history("user-1", limit=2)
    assert [(p.sentiment, p.changed_by) for p in history.items] == [
        (0.2, "manual"), (0.3, "manual"),
    ]


async def test_delete_chat_removes_its_local_data(seeded, monkeypatch):
    from core.sleep.state import get_current_state

    log_dir = seeded / "logs"
    media_dir = seeded / "media"
    log_dir.mkdir()
    media_dir.mkdir()
    monkeypatch.setattr(chat_deletion.settings, "LOG_DIR", str(log_dir))
    monkeypatch.setattr(chat_deletion.settings, "MEDIA_DIR", str(media_dir))

    paths = {name: media_dir / name for name in ("alpha.ogg", "alpha.wav", "shared.jpg", "cached.jpg")}
    for path in paths.values():
        path.write_bytes(b"sample")
    keep_file = seeded / "external.jpg"
    keep_file.write_bytes(b"sample")
    chunk_id = db.add_chunk("chat-1", "user-1", "alpha photo", kind="photo", media_path=str(paths["alpha.ogg"]),
                            telegram_message_id=100, role="user")
    db.add_chunk("chat-2", "user-1", "beta photo", kind="photo", media_path=str(paths["shared.jpg"]))
    db.log_media("chat-1", "user-1", str(paths["shared.jpg"]))
    db.log_media("chat-1", "user-1", str(keep_file))
    buffer.push_message("chat-1", "alpha photo", source_chunk_id=chunk_id)
    buffer.push_summary("chat-1", "alpha summary")
    buffer.push_message("chat-2", "beta message")
    add_diary_entry("shared diary")

    fact_id = db.add_memory("user-1", "alpha fact", source_chat_id="chat-1", faiss_id=1)
    kept_fact = db.add_memory("user-1", "beta fact", source_chat_id="chat-2", faiss_id=2)
    unsourced = db.add_memory("user-1", "manual fact")
    db.update_chunk_faiss_id(chunk_id, 1)
    indexer = MemoryIndexer(vector=VectorMemory(str(seeded / "facts.index"), dim=2),
                            chunk_vector=VectorMemory(str(seeded / "chunks.index"), dim=2), embedder=object())
    indexer.vector.add(np.array([[0, 1], [1, 0]], dtype=np.float32), [1, 2])
    indexer.chunk_vector.add(np.array([[0, 1]], dtype=np.float32), [1])
    monkeypatch.setattr(chat_deletion, "get_indexer", lambda: indexer)

    db.ensure_user_exists("user-2", "Beta")
    get_current_state()
    get_presence()
    with closing(db.get_conn()) as conn, conn:
        conn.execute("INSERT INTO chat_members(chat_id,user_id) VALUES ('chat-2','user-2')")
        conn.execute("INSERT INTO chat_mutes VALUES ('chat-1', 9999999999)")
        conn.execute("INSERT INTO sleep_message_queue(session_id,chat_id,user_id,content) "
                     "VALUES ('session-1','chat-1','user-1','alpha message')")
        conn.execute("INSERT INTO sleep_dialog_summary_log(session_id,chat_id,summary_text) "
                     "VALUES ('session-1','chat-1','alpha summary')")
        conn.executemany("INSERT INTO sleep_transaction_staging(session_id,operation_type,target_table,payload,applied) "
                         "VALUES ('session-1','insert',?,?,1)", [
                             ("context_buffer.chat_chat-1", '{"summary_text":"alpha summary"}'),
                             ("memories", '{"source_chat_id":"chat-1","content":"alpha fact"}'),
                             ("context_buffer.chat_chat-2", '{"summary_text":"beta summary"}'),
                         ])
        conn.execute("UPDATE presence_state SET state='dialog',focus_chat_id='chat-1' WHERE id=1")
        conn.execute("INSERT INTO media_assets(chunk_id, chat_id, media_key, kind, local_path) VALUES (?, ?, ?, ?, ?)",
                     (chunk_id, "chat-1", chunk_id, "photo", str(paths["cached.jpg"])))
        conn.execute("INSERT INTO user_portraits VALUES ('user-1', ?, '{}', 'revision-1')", (json.dumps([
            {"text": "alpha item", "facts": {fact_id: "digest"}, "expires_on": None},
            {"text": "manual item", "facts": {}, "expires_on": None, "manual": True},
        ]),))

    logs = {
        "pipeline_alpha.json": {"chat_id": "chat-1"},
        "pipeline_reply.json": {"chat_id": "proactive", "reply_chat_id": "chat-1"},
        "pipeline_beta.json": {"chat_id": "chat-2"},
    }
    for name, data in logs.items():
        (log_dir / name).write_text(json.dumps(data))

    profile = users_api._user_detail("user-1")
    assert {c.chat_id: c.messages_count for c in profile.chats} == {"chat-1": 3, "chat-2": 2}
    assert [c.chat_id for c in users_api._user_detail("user-2").chats] == ["chat-2"]
    assert await users_api.delete_user_chat("user-1", "chat-1") == {"success": True}

    with closing(db.get_conn()) as conn:
        for table in ("chats", "chunks", "chat_mutes", "chat_aliases", "media_assets", "media_logs",
                      "message_archive", "sleep_message_queue", "sleep_dialog_summary_log"):
            assert not conn.execute(f"SELECT 1 FROM {table} WHERE chat_id='chat-1'").fetchone(), table
        assert [row[0] for row in conn.execute("SELECT target_table FROM sleep_transaction_staging")] == [
            "context_buffer.chat_chat-2",
        ]
    with closing(buffer._get_conn()) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='chat_chat_1'").fetchone()
        assert conn.execute("SELECT content FROM chat_chat_2").fetchone()[0] == "beta message"
        assert conn.execute("SELECT content_md FROM diary_entries").fetchone()[0] == "shared diary"
    assert not db.get_memory(fact_id)
    assert db.get_memory(kept_fact) and db.get_memory(unsourced)
    assert indexer.vector.ids() == {2}
    assert indexer.chunk_vector.ids() == set()
    assert get_presence()["state"] == "rest"
    assert {name for name, path in paths.items() if path.exists()} == {"shared.jpg"}
    assert keep_file.exists()
    assert {path.name for path in log_dir.iterdir()} == {"pipeline_beta.json"}
    updated = users_api._user_detail("user-1")
    assert [c.chat_id for c in updated.chats] == ["chat-2"]
    assert updated.saved_portrait.items == ["manual item"]


async def test_delete_chat_checks_ownership_and_sleep(seeded):
    from core.sleep.state import SleepState, set_state

    for user_id in ("missing", "bot-1"):
        with pytest.raises(HTTPException) as exc:
            await users_api.delete_user_chat(user_id, "chat-1")
        assert exc.value.status_code == 404
    set_state(SleepState.SLEEPING, session_id="session-1")
    with pytest.raises(HTTPException) as exc:
        await users_api.delete_user_chat("user-1", "chat-1")
    assert exc.value.status_code == 409
    assert db.get_recent_chunks("chat-1")


async def test_row_failure_keeps_chat_and_buffer(seeded):
    buffer.push_message("chat-1", "alpha message")
    with closing(db.get_conn()) as conn:
        conn.execute("""CREATE TRIGGER reject_chat BEFORE DELETE ON chats
                        BEGIN SELECT RAISE(ABORT, 'delete failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="delete failed"):
        await users_api.delete_user_chat("user-1", "chat-1")
    assert len(db.get_recent_chunks("chat-1")) == 2
    assert [row["content"] for row in buffer.get_context("chat-1")] == ["alpha message"]


async def test_delete_waits_for_active_chat(seeded):
    pytest.importorskip("fcntl")
    with try_chat_lock("chat-1") as acquired:
        assert acquired
        with pytest.raises(HTTPException) as exc:
            await users_api.delete_user_chat("user-1", "chat-1")
        assert exc.value.status_code == 409
        assert db.get_recent_chunks("chat-1")
    assert await users_api.delete_user_chat("user-1", "chat-1") == {"success": True}


async def test_interrupted_cleanup_can_be_retried(seeded, monkeypatch):
    def fail(paths):
        raise OSError("simulated unlink failure")

    with monkeypatch.context() as broken:
        broken.setattr(chat_deletion, "_remove_media", fail)
        with pytest.raises(HTTPException) as exc:
            await users_api.delete_user_chat("user-1", "chat-1")
        assert exc.value.status_code == 503
    assert not db.get_recent_chunks("chat-1")
    assert await users_api.delete_user_chat("user-1", "chat-1") == {"success": True}
    with pytest.raises(HTTPException) as exc:
        await users_api.delete_user_chat("user-1", "chat-1")
    assert exc.value.status_code == 404


async def test_forget_peer_after_their_chat_was_already_deleted(seeded, monkeypatch):
    assert await users_api.delete_user_chat("user-1", "chat-1") == {"success": True}
    await users_api.update_user("user-1", users_api.UserUpdateRequest(sentiment=0.7, preferred_name="Alpha"))
    await users_api.edit_portrait("user-1", users_api.PortraitUpdateRequest(items=["alpha profile"], revision=None))
    fact = db.add_memory("user-1", "alpha manual fact", faiss_id=1)
    db.ensure_user_exists("user-2", "Beta")
    other_fact = db.add_memory("user-2", "beta fact", source_chat_id="chat-2", faiss_id=2)
    indexer = MemoryIndexer(vector=VectorMemory(str(seeded / "facts.index"), dim=2),
                            chunk_vector=VectorMemory(str(seeded / "chunks.index"), dim=2), embedder=object())
    indexer.vector.add(np.array([[0, 1], [1, 0]], dtype=np.float32), [1, 2])
    monkeypatch.setattr(chat_deletion, "get_indexer", lambda: indexer)
    with closing(db.get_conn()) as conn, conn:
        conn.execute("INSERT INTO relationship_progress(user_id, assessed_day) VALUES ('user-1', '2030-01-01')")
    assert {u.user_id for u in (await users_api.list_users(search=None)).items} == {"user-1", "user-2"}

    assert await users_api.delete_user("user-1") == {"success": True}

    assert {u.user_id for u in (await users_api.list_users(search=None)).items} == {"user-2"}
    with pytest.raises(HTTPException) as exc:
        await users_api.get_user("user-1")
    assert exc.value.status_code == 404
    assert db.get_memory(fact) is None
    assert db.get_memory(other_fact)["content"] == "beta fact"
    assert indexer.vector.ids() == {2}
    assert db.get_recent_chunks("chat-2")[0]["content"] == "hi in another chat"
    with closing(db.get_conn()) as conn:
        for table in ("users", "user_portraits", "user_attitude_history", "relationship_progress"):
            assert conn.execute(f"SELECT 1 FROM {table} WHERE user_id='user-1'").fetchone() is None

    with pytest.raises(HTTPException) as exc:
        await users_api.update_user("user-1", users_api.UserUpdateRequest(sentiment=0.8))
    assert exc.value.status_code == 404
    db.ensure_user_exists("user-1", "Alpha")
    fresh = await users_api.get_user("user-1")
    assert fresh.sentiment == 0
    assert fresh.memories_count == 0
    assert fresh.saved_portrait is None


async def test_forget_peer_preserves_other_chats_and_their_history(seeded, monkeypatch):
    log_dir = seeded / "logs"
    log_dir.mkdir()
    monkeypatch.setattr(chat_deletion.settings, "LOG_DIR", str(log_dir))
    db.ensure_user_exists("101", "Alpha")
    db.ensure_user_exists("102", "Beta")
    for cid in ("101", "102", "legacy-direct", "legacy-shared"):
        db.ensure_chat_exists(cid, cid)
        db.add_chunk(cid, "101", "alpha message")
        db.add_chunk(cid, "bot-1", "alpha reply")
        buffer.push_message(cid, "buffered message")
        (log_dir / f"pipeline_{cid}.json").write_text(json.dumps({"chat_id": cid, "user_id": "101"}))
    db.add_chunk("102", "102", "beta message")
    db.add_chunk("legacy-shared", "102", "beta message")
    db.log_media("legacy-shared", "101", "sample.jpg")
    with closing(db.get_conn()) as conn, conn:
        conn.executemany("INSERT INTO chat_members (chat_id, user_id) VALUES ('legacy-shared', ?)",
                         [("101",), ("102",)])
    private_fact = db.add_memory("102", "derived from deleted chat", source_chat_id="101")
    peer_fact = db.add_memory("101", "comes from another chat", source_chat_id="102")
    other_fact = db.add_memory("102", "beta fact", source_chat_id="102")
    legacy_log = log_dir / "pipeline_legacy.json"
    legacy_log.write_text(json.dumps({"user_id": 101}))

    assert await users_api.delete_user("101") == {"success": True}

    assert db.get_memory(private_fact) is None
    assert db.get_memory(peer_fact) is None
    assert db.get_memory(other_fact)["content"] == "beta fact"
    with closing(db.get_conn()) as conn:
        assert [row[0] for row in conn.execute("SELECT chat_id FROM chats ORDER BY chat_id")] == [
            "102", "chat-1", "chat-2", "legacy-shared",
        ]
        assert conn.execute("SELECT user_id FROM media_logs WHERE chat_id='legacy-shared'").fetchone()[0] is None
        assert conn.execute("SELECT user_id FROM chat_members WHERE chat_id='legacy-shared'").fetchone()[0] == "102"
    with closing(buffer._get_conn()) as conn:
        assert {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE name GLOB 'chat_*'")} == {
            "chat_102", "chat_legacy_shared",
        }
    for cid in ("102", "legacy-shared"):
        chunks = db.get_recent_chunks(cid)
        assert [c["content"] for c in chunks] == ["alpha message", "alpha reply", "beta message"]
        assert [c["user_id"] for c in chunks] == [None, "bot-1", "102"]
    assert {path.name for path in log_dir.iterdir()} == {"pipeline_102.json", "pipeline_legacy-shared.json"}
    assert {u.user_id for u in (await users_api.list_users(search=None)).items} == {"user-1", "102"}


async def test_forget_peer_rolls_back_when_profile_deletion_fails(seeded):
    buffer.push_message("chat-1", "alpha message")
    fact = db.add_memory("user-1", "alpha fact")
    with closing(db.get_conn()) as conn:
        conn.execute("""CREATE TRIGGER reject_peer BEFORE DELETE ON users
                        BEGIN SELECT RAISE(ABORT, 'delete failed'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="delete failed"):
        await users_api.delete_user("user-1")
    assert db.get_user_info("user-1")["user_name"] == "Alpha"
    assert db.get_memory(fact)
    assert len(db.get_recent_chunks("chat-1")) == 2
    assert [row["content"] for row in buffer.get_context("chat-1")] == ["alpha message"]
