"""Confirmed Telegram messages reach the canonical conversation chunks."""

import asyncio
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pytdbot import types

from core import db, delivery, queue
from core.bot import MilaUserbot
from core.chat_deletion import delete_chat
from core.context import buffer
from core.memory.indexer import MemoryIndexer
from core.presence import enter_dialog, mute_chat
from core.sleep import manager as sleep_manager


@pytest.fixture
def capture_bot(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "mila.db"))
    monkeypatch.setattr(buffer, "CONTEXT_DB_PATH", str(tmp_path / "context_buffer.db"))
    db.init_db()
    db.ensure_chat_exists("101", "Chat 1")
    bot = MilaUserbot.__new__(MilaUserbot)
    bot.me = SimpleNamespace(id=42)
    bot.indexer = MemoryIndexer.__new__(MemoryIndexer)
    bot.indexer._schedule = lambda coro: coro.close()
    bot.messages = queue.MessageCoordinate(bot)
    return bot


def _message(message_id, *, outgoing=False, content=None):
    return SimpleNamespace(
        id=message_id, chat_id=101, from_id=42 if outgoing else 101,
        is_outgoing=outgoing, sender_id=types.MessageSenderUser(user_id=42 if outgoing else 101),
        sending_state=None, scheduling_state=None, date=1_760_000_000,
        content=content or types.MessageText(text=types.FormattedText(text="alpha")),
    )


def _client():
    return SimpleNamespace(
        getChat=AsyncMock(return_value=SimpleNamespace(
            type=types.ChatTypePrivate(user_id=101), title="Chat 1")),
        getUser=AsyncMock(return_value=types.User(first_name="User", last_name="")),
        sendChatAction=AsyncMock(),
        viewMessages=AsyncMock(return_value=types.Ok()),
    )


async def test_only_incoming_messages_in_the_focused_chat_are_marked_read(capture_bot):
    client = _client()
    capture_bot.handle_text_message = AsyncMock()

    await capture_bot.handle_new_message(client, _message(1))
    enter_dialog("202", journal=False)
    await capture_bot.handle_new_message(client, _message(2))
    client.viewMessages.assert_not_awaited()

    enter_dialog("101", journal=False)
    await capture_bot.handle_new_message(client, _message(3))
    kwargs = client.viewMessages.await_args.kwargs
    assert kwargs["chat_id"] == 101
    assert kwargs["message_ids"] == [3]
    assert kwargs["force_read"] is True
    assert client.viewMessages.await_count == 1


@pytest.mark.parametrize("sleeping", [False, True])
async def test_incoming_caption_is_archived_before_processing(capture_bot, monkeypatch, sleeping):
    monkeypatch.setattr(queue, "push_message", Mock())
    monkeypatch.setattr(sleep_manager, "is_sleeping", lambda: sleeping)
    enqueue_sleep_message = Mock()
    monkeypatch.setattr(sleep_manager, "queue_incoming_message", enqueue_sleep_message)

    async def worker(client, chat_id):
        assert db.get_recent_chunks(chat_id)[0]["content"] == "[гифка: alpha caption]"

    monkeypatch.setattr(capture_bot.messages, "_worker", worker)
    animation = types.MessageAnimation(caption=types.FormattedText(text="alpha caption"))
    await capture_bot.handle_new_message(_client(), _message(1, content=animation))

    if sleeping:
        enqueue_sleep_message.assert_called_once_with("101", "101", "[гифка: alpha caption]",
                                                     source_chunk_id=db.get_recent_chunks("101")[0]["chunk_id"])
    else:
        await capture_bot.messages._tasks["101"]
        enqueue_sleep_message.assert_not_called()
    row, = db.get_recent_chunks("101")
    assert row["content"] == "[гифка: alpha caption]"
    assert row["time_start"] == "2025-10-09T08:53:20+00:00"
    with closing(db.get_conn()) as conn:
        assert tuple(conn.execute(
            "SELECT telegram_message_id, role FROM message_archive WHERE chunk_id=?",
            (row["chunk_id"],),
        ).fetchone()) == ("1", "user")


@pytest.mark.parametrize("sleeping", [False, True])
async def test_mute_preserves_history_without_scheduling_notifications(capture_bot, monkeypatch, sleeping):
    push = Mock()
    sleep_queue = Mock()
    worker = AsyncMock()
    monkeypatch.setattr(queue, "push_message", push)
    monkeypatch.setattr(sleep_manager, "is_sleeping", lambda: sleeping)
    monkeypatch.setattr(sleep_manager, "queue_incoming_message", sleep_queue)
    monkeypatch.setattr(capture_bot.messages, "_worker", worker)
    deadline, _ = mute_chat("101", 1)

    await capture_bot.handle_new_message(_client(), _message(1))

    assert db.get_recent_chunks("101")[0]["content"] == "alpha"
    push.assert_called_once()
    sleep_queue.assert_not_called()
    assert not capture_bot.messages._tasks
    assert not capture_bot.messages._pending

    monkeypatch.setattr(db, "time", SimpleNamespace(time=deadline.timestamp))
    monkeypatch.setattr(sleep_manager, "is_sleeping", lambda: False)
    await capture_bot.handle_new_message(_client(), _message(2))
    await capture_bot.messages._tasks["101"]
    assert capture_bot.messages._pending["101"] == [(2, "alpha")]
    worker.assert_awaited_once()


async def test_muted_chat_drops_previously_queued_batch(capture_bot):
    coordinator = capture_bot.messages
    event = coordinator._events["101"] = asyncio.Event()
    event.set()
    coordinator._pending["101"] = [(1, "alpha")]
    coordinator._batch_media["101"] = {"fresh_ids": ["chunk-1"]}
    mute_chat("101", 1)

    assert await coordinator._generate_for_chat(_client(), "101") is False
    assert not coordinator._pending
    assert not coordinator._batch_media
    assert not event.is_set()


async def test_new_message_does_not_replay_a_deleted_batch(capture_bot, monkeypatch):
    monkeypatch.setattr(queue, "push_message", Mock())
    monkeypatch.setattr(sleep_manager, "is_sleeping", lambda: False)
    coordinator = capture_bot.messages
    monkeypatch.setattr(coordinator, "_worker", AsyncMock())
    await capture_bot.handle_new_message(_client(), _message(1))
    await coordinator._tasks["101"]
    assert coordinator._pending["101"] == [(1, "alpha")]

    assert delete_chat("101", "101")
    await capture_bot.handle_new_message(_client(), _message(2))
    await coordinator._tasks["101"]
    assert coordinator._pending["101"] == [(2, "alpha")]


@pytest.mark.parametrize("telegram_update_first", [False, True])
async def test_failed_batch_archives_only_confirmed_bubble(
    capture_bot, monkeypatch, telegram_update_first,
):
    monkeypatch.setattr(delivery, "push_message", Mock())
    monkeypatch.setattr(delivery.random, "uniform", lambda *_: 0)
    client = _client()
    confirmed = _message(2, outgoing=True)
    client.sendTextMessage = AsyncMock(side_effect=[
        confirmed, types.Error(code=400, message="failed"),
    ])
    capture_bot.handle_text_message = AsyncMock()
    pending = _message(3, outgoing=True)
    pending.sending_state = types.MessageSendingStatePending()
    await capture_bot.handle_new_message(client, pending)
    assert db.get_recent_chunks("101") == []

    if telegram_update_first:
        await capture_bot.handle_new_message(client, confirmed)
        assert db.get_recent_chunks("101")[0]["content"] == "alpha"

    result = await delivery.deliver_messages(
        client=client, target="101", my_user_id="42", bubbles=["alpha", "beta"],
        full_response="turn detail", indexer=capture_bot.indexer,
    )

    if not telegram_update_first:
        await capture_bot.handle_new_message(client, confirmed)

    capture_bot.handle_text_message.assert_not_awaited()
    assert not result.ok
    assert result.sent == 1
    row, = db.get_recent_chunks("101")
    assert row["content"] == "alpha"
    assert row["user_id"] == "42"
    assert row["llm_full_response"] == "turn detail"
    with closing(db.get_conn()) as conn:
        assert tuple(conn.execute(
            "SELECT telegram_message_id, role FROM message_archive WHERE chunk_id=?",
            (row["chunk_id"],),
        ).fetchone()) == ("2", "assistant")


async def test_private_replay_edit_revoke_and_no_resurrection(capture_bot, monkeypatch):
    from core.memory import message_archive as archive, originals
    from core import action_journal
    worker = AsyncMock()
    monkeypatch.setattr(capture_bot.messages, "_worker", worker)
    monkeypatch.setattr(sleep_manager, "is_sleeping", lambda:False)
    incoming = _message(7)
    for _ in range(2):
        await capture_bot.handle_new_message(_client(), incoming)
    await capture_bot.messages._tasks["101"]
    assert capture_bot.messages._pending["101"] == [(7,"alpha")]
    row, = db.get_recent_chunks("101")
    cid = row["chunk_id"]
    assert len(buffer.get_context("101")) == 1
    worker.assert_awaited_once()
    old = buffer.get_context("101")[0]
    db.ensure_user_exists("202", "Other")
    secondary = archive.record_message("202","untouched",role="user",telegram_message_id=7)
    fid = db.add_memory("101","unsupported after edit",source_chat_id="101",source_message_id="7")
    action_journal.record_send_message("101", "old quote",source_ids=[cid])
    other = archive.record_message("101","second original",role="user",telegram_message_id=12)
    buffer.push_message("101","second original",source_chunk_id=other)
    buffer.compress_messages_into_summary("101","obsolete summary", [e["id"] for e in buffer.get_context("101")])
    assert len(buffer.get_context("101")) == 1
    replacement = types.UpdateMessageContent(chat_id=101,message_id=7,
        new_content=types.MessageText(text=types.FormattedText(text="beta")))
    capture_bot.handle_content_update(replacement)
    capture_bot.handle_content_update(replacement)
    assert db.get_chunk(cid)["content"]=="beta"
    assert db.get_chunk(cid)["time_start"]==row["time_start"]
    assert capture_bot.messages._pending["101"]==[(7,"beta")]
    assert not db.get_memory(fid)
    assert sorted(e["content"] for e in buffer.get_context("101"))==["beta","second original"]
    assert not archive._read_hits("101",query="alpha",limit=2)
    assert archive._read_hits("101",query="beta",limit=2)[0]["message_id"]==cid
    assert "old quote" not in action_journal.get_journal_context()
    with closing(db.get_conn()) as conn:
        assert tuple(conn.execute("SELECT revision,deleted FROM private_original_state WHERE chunk_id=?", (cid,)).fetchone()) == (1,0)
    for permanent,cache in ((False,False),(True,True)):
        capture_bot.handle_delete_update(types.UpdateDeleteMessages(chat_id=101,message_ids=[7],is_permanent=permanent,from_cache=cache))
        assert db.get_chunk(cid)["content"]=="beta"
    withdrawn = types.UpdateDeleteMessages(chat_id=101,message_ids=[7],is_permanent=True,from_cache=False)
    capture_bot.handle_delete_update(withdrawn)
    capture_bot.handle_delete_update(withdrawn)
    capture_bot.handle_content_update(replacement)
    await capture_bot.handle_new_message(_client(),incoming)
    capture_bot.messages._restore_pending("101", [(7,"alpha")])
    assert not capture_bot.messages._pending["101"]
    assert buffer.restore_messages("101",[old])==0
    assert db.get_chunk(cid) is None and not archive._read_hits("101",query="beta",limit=2)
    assert db.get_chunk(secondary)["content"]=="untouched"
    assert [e["content"] for e in buffer.get_context("101")]==["second original"]
    with closing(db.get_conn()) as conn:
        assert tuple(conn.execute("SELECT revision,deleted FROM private_original_state WHERE chunk_id=?", (cid,)).fetchone()) == (2,1)


async def test_sleeping_capture_links_queue(capture_bot,monkeypatch):
    from core.sleep import state
    state._ensure_sleep_tables()
    monkeypatch.setattr(sleep_manager,"is_sleeping",lambda:True)
    monkeypatch.setattr(sleep_manager,"queue_incoming_message",
                        lambda chat,user,text,**kw:state.queue_message("test-session",chat,user,text,**kw))
    for _ in range(2):
        await capture_bot.handle_new_message(_client(),_message(5))
    capture_bot.handle_content_update(types.UpdateMessageContent(chat_id=101,message_id=5,
        new_content=types.MessageText(text=types.FormattedText(text="fresh"))))
    with closing(db.get_conn()) as conn:
        assert [r[0] for r in conn.execute("SELECT content FROM sleep_message_queue")]==["fresh"]
    capture_bot.handle_delete_update(types.UpdateDeleteMessages(chat_id=101,message_ids=[5],is_permanent=True,from_cache=False))
    with closing(db.get_conn()) as conn:
        assert not conn.execute("SELECT 1 FROM sleep_message_queue").fetchone()


async def test_cross_dm_log_retracted_and_late_writer_keeps_only_metadata(capture_bot,monkeypatch,tmp_path):
    import json
    from core import action_journal, pipeline
    from core.memory import source_trace, message_archive
    monkeypatch.setattr(pipeline.settings,"LOG_DIR",str(tmp_path/"logs"))
    cid = message_archive.record_message("101","private marker",role="assistant",telegram_message_id=8)
    action_journal.record_send_message("101","private marker",source_ids=[cid])
    trace = {}
    token = source_trace.active.set(trace)
    try:
        prompt = action_journal.get_journal_context()
    finally:
        source_trace.active.reset(token)
    assert "private marker" not in prompt and trace=={}
    # The separate diagnostic-original retraction still applies to actually recalled text.
    result = {"system_prompt":"private marker","success":True,"_original_sources":{cid:["101",0]}}
    await pipeline.save_pipeline_log(result, "secondary", "202", "202")
    capture_bot.handle_delete_update(types.UpdateDeleteMessages(chat_id=101,message_ids=[8],is_permanent=True,from_cache=False))
    await pipeline.save_pipeline_log(result,"secondary","202","202")
    traces = list((tmp_path/"logs").glob("pipeline*.json"))
    assert len(traces)==2 and all(json.loads(p.read_text())["redacted"] for p in traces)
    assert all("private marker" not in p.read_text() for p in traces)


@pytest.mark.parametrize("change",["delete","edit"])
async def test_correction_while_resolving_new_chat(capture_bot,monkeypatch,change):
    monkeypatch.setattr(capture_bot.messages,"_worker",AsyncMock())
    client = _client()
    gate = asyncio.Event()
    entered=asyncio.Event()
    async def resolve(chat_id):
        entered.set()
        await gate.wait()
        return SimpleNamespace(type=types.ChatTypePrivate(user_id=101),title="Chat")
    client.getChat=AsyncMock(side_effect=resolve)
    task=asyncio.create_task(capture_bot.handle_new_message(client,_message(9)))
    await asyncio.wait_for(entered.wait(),timeout=3)
    if change=="delete":
        capture_bot.handle_delete_update(types.UpdateDeleteMessages(chat_id=101,message_ids=[9],is_permanent=True,from_cache=False))
    else:
        capture_bot.handle_content_update(types.UpdateMessageContent(chat_id=101,message_id=9,
            new_content=types.MessageText(text=types.FormattedText(text="revised"))))
    gate.set()
    await task
    await capture_bot.handle_new_message(client,_message(9))
    assert [r["content"] for r in db.get_recent_chunks("101")]==([] if change=="delete" else ["revised"])
    if change=="edit":
        await capture_bot.messages._tasks["101"]
        assert capture_bot.messages._pending["101"]==[(9,"revised")]


async def test_compressed_summary_carries_sources_without_exposing_ids_to_model(capture_bot):
    from core.memory import message_archive, source_trace
    cid = message_archive.record_message("101","older original",role="user",telegram_message_id=41)
    buffer.push_message("101","older original",source_chunk_id=cid)
    sid = buffer.get_context("101")[0]["id"]
    buffer.compress_messages_into_summary("101","shorter synthetic summary",[sid])
    visible,history = capture_bot._build_histories("101")
    tracked = {}
    source_trace.history(tracked,history)
    assert tracked == {cid:["101",0]} and cid not in str(history) and cid not in str(visible)


@pytest.mark.parametrize("change", ["delete", "edit"])
async def test_correction_while_waiting_for_outgoing_capture_lease(capture_bot, change):
    from core.chat_activity import try_chat_lock
    with try_chat_lock("101", deleting=True) as acquired:
        assert acquired
        task = asyncio.create_task(capture_bot.handle_new_message(_client(), _message(13, outgoing=True)))
        await asyncio.sleep(.01)
        assert not task.done()
        if change == "delete":
            capture_bot.handle_delete_update(types.UpdateDeleteMessages(
                chat_id=101,message_ids=[13],is_permanent=True,from_cache=False))
        else:
            capture_bot.handle_content_update(types.UpdateMessageContent(chat_id=101,message_id=13,
                new_content=types.MessageText(text=types.FormattedText(text="fresh"))))
    await asyncio.wait_for(task,timeout=2)
    assert [r["content"] for r in db.get_recent_chunks("101")] == ([] if change=="delete" else ["fresh"])
    await capture_bot.handle_new_message(_client(), _message(13, outgoing=True))
    assert [r["content"] for r in db.get_recent_chunks("101")] == ([] if change=="delete" else ["fresh"])


@pytest.mark.parametrize("other_source", [None, "missing", "cross_chat"])
def test_mixed_summary_never_loses_unrestorable_rows(capture_bot, other_source):
    from core.memory import message_archive
    cid=message_archive.record_message("101","original",role="user",telegram_message_id=41)
    if other_source == "cross_chat":
        other_source = message_archive.record_message("202","external",role="user",telegram_message_id=41)
    buffer.push_message("101","original",source_chunk_id=cid)
    buffer.push_message("101","unrelated buffered memory",source_chunk_id=other_source)
    rows=buffer.get_context("101")
    assert not buffer.summary_sources_restorable("101",rows)
    with pytest.raises(ValueError,match="cannot be restored"):
        buffer.compress_messages_into_summary("101","shared summary",[r["id"] for r in rows])
    assert buffer.get_context("101")==rows
    capture_bot.handle_delete_update(types.UpdateDeleteMessages(
        chat_id=101,message_ids=[41],is_permanent=True,from_cache=False))
    assert [r["content"] for r in buffer.get_context("101")]==["unrelated buffered memory"]
