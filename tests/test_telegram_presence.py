"""Telegram status and read receipts follow the persisted dialogue focus."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pytdbot import types

from core import db
from core.bot import MilaUserbot
from core.presence import enter_dialog, enter_working, mute_chat, set_presence_change_listener
from core.tg_adapter import mark_chat_read


async def test_status_follows_dialogue_switch_and_exit(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "mila.db"))
    db.init_db()
    db.ensure_chat_exists("101", "Chat 1")
    db.ensure_chat_exists("202", "Chat 2")
    calls = asyncio.Queue()

    async def set_option(*, name, value):
        assert name == "online"
        calls.put_nowait(("online", value.value))
        return types.Ok()

    async def view_messages(*, chat_id, message_ids, source, force_read):
        assert force_read
        calls.put_nowait(("read", chat_id, message_ids))
        return types.Ok()

    client = SimpleNamespace(
        setOption=set_option,
        getChat=AsyncMock(return_value=SimpleNamespace(
            unread_count=3, last_message=SimpleNamespace(id=30, sending_state=None),
        )),
        viewMessages=view_messages,
    )
    bot = MilaUserbot.__new__(MilaUserbot)
    bot.app = client
    changed = asyncio.Event()
    set_presence_change_listener(changed.set)
    watcher = asyncio.create_task(bot._watch_telegram_presence(changed))

    async def next_call():
        return await asyncio.wait_for(calls.get(), timeout=1)

    try:
        assert await next_call() == ("online", False)
        enter_dialog("101", journal=False)
        assert await next_call() == ("online", True)
        assert await next_call() == ("read", 101, [30])

        enter_dialog("202", journal=False)
        assert await next_call() == ("read", 202, [30])
        mute_chat("202", 1)
        assert await next_call() == ("online", False)

        enter_dialog("101", journal=False)
        assert await next_call() == ("online", True)
        assert await next_call() == ("read", 101, [30])
        enter_working(journal=False)
        assert await next_call() == ("online", False)
    finally:
        set_presence_change_listener(None)
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


async def test_read_receipt_skips_pending_send():
    client = SimpleNamespace(
        getChat=AsyncMock(return_value=SimpleNamespace(
            unread_count=2, last_message=SimpleNamespace(id=30, sending_state=object()),
        )),
        getChatHistory=AsyncMock(return_value=SimpleNamespace(messages=[
            SimpleNamespace(id=30, sending_state=object()),
            SimpleNamespace(id=20, sending_state=None),
        ])),
        viewMessages=AsyncMock(return_value=types.Ok()),
    )
    assert await mark_chat_read(client, 101)
    assert client.viewMessages.await_args.kwargs["message_ids"] == [20]


async def test_read_receipt_is_skipped_when_focus_has_moved():
    client = SimpleNamespace(
        getChat=AsyncMock(return_value=SimpleNamespace(
            unread_count=2, last_message=SimpleNamespace(id=30, sending_state=None),
        )),
        viewMessages=AsyncMock(),
    )
    assert not await mark_chat_read(client, 101, still_focused=lambda: False)
    client.viewMessages.assert_not_awaited()
