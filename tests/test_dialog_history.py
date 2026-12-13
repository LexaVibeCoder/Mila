"""Time cues are reconstructed from the visible chat, never stored as replies."""

from datetime import datetime

import pytest

from config import settings
from core import bot
from core.context import history
from core.test_chat import store


def _freeze(monkeypatch, instant):
    monkeypatch.setattr(history, "now_local", lambda: datetime.fromisoformat(instant))


def _entry(role, at, text="alpha"):
    return {"role": role, "created_at": at, "content": text}


def _cues(messages):
    return [msg["content"] for msg in messages if msg["role"] == "system"]


@pytest.mark.parametrize("at, expected", [
    ("10:10:00", []),
    ("10:10:01", ["Прошло 10 минут"]),
    ("10:12:59", ["Прошло 12 минут"]),
    ("10:21:00", ["Прошла 21 минута"]),
    ("10:23:00", ["Прошло 23 минуты"]),
])
def test_pending_pause_counts_from_latest_user_only(monkeypatch, at, expected):
    _freeze(monkeypatch, f"2030-01-02T{at}+00:00")
    entries = [_entry("user", "2030-01-02 09:00:00"), _entry("user", "2030-01-02 10:00:00")]
    assert _cues(history.build_dialog_history(entries)) == expected


def test_telegram_history_keeps_cues_in_place_without_storing_them(monkeypatch):
    monkeypatch.setattr(settings, "LOCAL_TIMEZONE", "Asia/Yekaterinburg")
    _freeze(monkeypatch, "2030-01-03T00:05:00+05:00")
    entries = [
        {"type": "summary", "content": "summary", "created_at": "2029-01-01 01:00:00"},
        {**_entry("user", "2030-01-02 18:50:00"), "source_chunk_id": "chunk-1"},
    ]
    monkeypatch.setattr(bot, "get_context_within_token_limit", lambda *args: entries)
    client = bot.MilaUserbot.__new__(bot.MilaUserbot)
    pending, internal = client._build_histories("chat-1")
    assert pending == [
        {"role": "system", "content": "[Summary previous conversation:]\nsummary"},
        {"role": "user", "content": "[2030-01-02 23:50:00] alpha"},
        {"role": "system", "content": "Наступил новый день"},
        {"role": "system", "content": "Прошло 15 минут"},
    ]
    assert internal[1]["_chunk_id"] == "chunk-1"
    assert internal[2:] == pending[2:]

    entries.extend([
        _entry("assistant", "2030-01-02 19:06:00", "(2030-01-03 00:06:00) beta"),
        _entry("assistant", "2030-01-02 19:07:00", "gamma"),
        _entry("user", "2030-01-02 20:00:00", "delta"),
    ])
    _freeze(monkeypatch, "2030-01-03T01:00:02+05:00")
    visible, _ = client._build_histories("chat-1")
    assert visible[:3] == pending[:3]
    assert visible[3:] == [
        {"role": "system", "content": "Прошло 16 минут"},
        {"role": "assistant", "content": "beta"},
        {"role": "assistant", "content": "gamma"},
        {"role": "user", "content": "[2030-01-03 01:00:00] delta"},
    ]
    assert entries[2]["content"].startswith("(")
    assert client._build_histories("chat-1")[0] == visible


def test_day_change_without_slow_reply_and_missing_times(monkeypatch):
    _freeze(monkeypatch, "2030-01-04T11:00:00+00:00")
    entries = [
        _entry("assistant", "2030-01-02 23:59:00"),
        _entry("user", "2030-01-04 10:59:00"),
        _entry("assistant", "invalid", "beta"),
    ]
    assert history.build_dialog_history(entries) == [
        {"role": "assistant", "content": "alpha"},
        {"role": "system", "content": "Наступил новый день"},
        {"role": "user", "content": "[2030-01-04 10:59:00] alpha"},
        {"role": "assistant", "content": "beta"},
    ]


def test_test_chat_uses_local_times_and_ignores_silence(monkeypatch):
    monkeypatch.setattr(settings, "LOCAL_TIMEZONE", "Asia/Yekaterinburg")
    _freeze(monkeypatch, "2030-01-03T00:40:00+05:00")
    sid = store.create_session(user_name="user-1")["session_id"]
    monkeypatch.setattr(store, "_now", lambda: "2030-01-02 23:50:00")
    store.append_message(sid, "user", "alpha")
    store.append_message(sid, "assistant", "", kind="silence")
    monkeypatch.setattr(store, "_now", lambda: "2030-01-03 00:03:00")
    store.append_message(sid, "assistant", "[2030-01-03 00:03] beta", kind="bubble")
    assert store.build_history(sid) == [
        {"role": "user", "content": "[2030-01-02 23:50:00] alpha"},
        {"role": "system", "content": "Наступил новый день"},
        {"role": "system", "content": "Прошло 13 минут"},
        {"role": "assistant", "content": "beta"},
    ]
    assert len(store.get_messages(sid)) == 3
    store.delete_session(sid)
