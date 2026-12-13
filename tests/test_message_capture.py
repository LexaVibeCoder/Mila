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
        enqueue_sleep_message.assert_called_once_with("101", "101", "[гифка: alpha caption]")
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
