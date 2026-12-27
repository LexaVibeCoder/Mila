"""Pipeline metrics, timestamps, paths and background failure delivery."""

import json
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from difflib import unified_diff
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pytdbot import types

import config
from core import db, local_time
from core.bot import MilaUserbot
from core.llm import alerts, persona
from core.llm.client import LLMRequestError
from core.needs.tracker import NeedsTracker
from core.sleep import processes, state
from Mila_observatory.api import dashboard, pipeline
from Mila_observatory.models import UserMessageItem


def test_paths_ignore_working_directory(monkeypatch, tmp_path):
    root = tmp_path / "project"
    monkeypatch.setattr(config, "PROJECT_DIR", root)
    monkeypatch.chdir(tmp_path)
    names = ("FAISS_TEXT_PATH", "FAISS_CHUNK_PATH", "LOG_DIR")
    for name in names:
        monkeypatch.delenv(name)
    defaults = config.Settings(_env_file=None)
    assert [getattr(defaults, n) for n in names] == [
        str(root / "data/faiss_text.index"), str(root / "data/faiss_chunks.index"), str(root / "logs")]
    for value, expected in (("relative/alpha", root / "relative/alpha"), (str(tmp_path), tmp_path)):
        settings = config.Settings(_env_file=None, **dict.fromkeys(names, value))
        assert all(getattr(settings, n) == str(expected) for n in names)


def test_local_day_shared_by_prompt_needs_and_observatory(monkeypatch, tmp_path):
    instant = datetime(2026, 1, 1, 22, 30, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return instant.astimezone(tz)

    monkeypatch.setattr(local_time, "datetime", Clock)
    monkeypatch.setattr(config.settings, "LOCAL_TIMEZONE", "Asia/Tokyo")
    from core import db
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "mila.db"))
    db.init_db()
    assert persona._get_profile_context("user-1")[2] == "2026-01-02 07:30"
    tracker = NeedsTracker()
    monkeypatch.setattr(tracker, "_get_seconds_since_last_msg", lambda **kw: 0)
    needs = tracker._compute_needs()
    assert needs["current_hour"] == 7
    expected = "2026-01-02T07:30:00+09:00"
    assert needs["timestamp"] == expected
    assert UserMessageItem(time_start="2026-01-01 22:30:00").model_dump()["time_start"] == expected


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="requires OS timezone switching")
def test_system_fallback_uses_offset_at_the_time_of_the_event(monkeypatch):
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", "Europe/Berlin")
            patch.setattr(config.settings, "LOCAL_TIMEZONE", "")
            time.tzset()
            assert local_time.local_iso("2026-01-01 12:00:00") == "2026-01-01T13:00:00+01:00"
            assert local_time.local_iso("2026-07-01 12:00:00") == "2026-07-01T14:00:00+02:00"
            patch.setattr(config.settings, "LOCAL_TIMEZONE", "Asia/Tokyo")
            # Old pipeline files recorded the server's wall time without an offset.
            assert local_time.local_iso("2026-07-01T12:00:00", naive_utc=False) == "2026-07-01T19:00:00+09:00"
    finally:
        time.tzset()


def test_explicit_utc_on_existing_tables_and_local_summary_period(tmp_path, monkeypatch):
    from core.llm.summary_guard import add_period_prefix

    path = tmp_path / "legacy.db"
    monkeypatch.setattr(db, "DB_PATH", str(path))
    monkeypatch.setattr(config.settings, "LOCAL_TIMEZONE", "Asia/Tokyo")
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE media_logs (media_id TEXT, chat_id TEXT, user_id TEXT,
                file_path TEXT, vlm_description TEXT, timestamp TEXT DEFAULT (datetime('now')));
            CREATE TABLE sleep_dialog_summary_log (id INTEGER PRIMARY KEY, session_id TEXT,
                chat_id TEXT, summary_text TEXT, messages_removed INTEGER,
                created_at TEXT DEFAULT (datetime('now')));
        """)
    db.init_db()
    media_id = db.log_media("chat-1", "user-1", "alpha.png")
    text = add_period_prefix("alpha summary", [{"created_at": "2026-01-01 22:30:00"}])
    state.log_dialog_summary("session-1", "chat-1", text, 1)
    with sqlite3.connect(path) as conn:
        media, = conn.execute("SELECT timestamp FROM media_logs WHERE media_id=?", (media_id,)).fetchone()
        created, summary = conn.execute("SELECT created_at, summary_text FROM sleep_dialog_summary_log").fetchone()
    assert summary == "[2026-01-02] alpha summary"
    for timestamp in (media, created):
        assert datetime.fromisoformat(timestamp).utcoffset() == timedelta(0)


def test_prompt_diff_handles_separate_hunks_and_blank_lines():
    original = "\n".join(f"line {i}" for i in range(24)) + "\n"
    changed = "\n\n" + original.replace("line 11\n", "").replace("line 22", "@@ alpha\n--- beta")
    diff = "\n".join(unified_diff(original.split("\n"), changed.split("\n"), lineterm=""))
    assert pipeline._apply_prompt_diff(original, diff) == changed
    assert pipeline._apply_prompt_diff("different", diff) is None


async def test_dashboard_latency_uses_valid_durations_in_retention_window(tmp_path, monkeypatch):
    monkeypatch.setattr(config.settings, "LOG_DIR", str(tmp_path))
    assert (await dashboard.get_dashboard()).turn_latency.model_dump() == {
        "count": 0, "p50_seconds": None, "p95_seconds": None}
    for i in range(201):
        path = tmp_path / f"pipeline_{i}.json"
        samples = {
            0: {"total": "999s"}, 1: {"total": "0.00s"}, 2: {"total": "2.0s"},
            3: {"proactive_total_ms": 4000, "total": "1s"}, 4: {"total_ms": 6000},
            5: {"total": "NaNs"}, 6: {"total_ms": -1}, 7: {"total": True},
        }
        data = {"success": i != 4, "timing": samples.get(i)}
        path.write_text(json.dumps(data) if i != 8 else "partial", encoding="utf-8")
        os.utime(path, (i + 1, i + 1))
    (tmp_path / "pipeline_future.json.tmp").write_text('{"timing":{"total":"999s"}}')
    latency = (await dashboard.get_dashboard()).turn_latency
    assert latency.count == 4
    assert latency.p50_seconds == 3
    assert latency.p95_seconds == pytest.approx(5.7)


async def test_daytime_failure_delivered_after_telegram_recovers(sleep_env, monkeypatch):
    sleep_env.seed_messages(5)
    monkeypatch.setattr(config.settings, "MAX_CONTEXT_TOKENS", 1)
    bot = SimpleNamespace(_ensure_summarizer=AsyncMock(), summarizer_llm=SimpleNamespace(
        generate=AsyncMock(side_effect=RuntimeError("private provider body"))))
    await MilaUserbot._compress_context(bot, "chat-1")
    assert len(sleep_env.messages()) == 5
    client = SimpleNamespace(createPrivateChat=AsyncMock(side_effect=[
        RuntimeError("offline"), SimpleNamespace(id=42, type=types.ChatTypePrivate(user_id=42))]),
        sendTextMessage=AsyncMock())
    await alerts.deliver_pending_alerts(client, 42)
    client.sendTextMessage.assert_not_awaited()
    await alerts.deliver_pending_alerts(client, 42)
    await alerts.deliver_pending_alerts(client, 42)
    client.sendTextMessage.assert_awaited_once()
    sent = client.sendTextMessage.await_args.kwargs
    assert sent["chat_id"] == 42
    assert "Дневное сжатие" in sent["text"] and "RuntimeError" in sent["text"]
    assert "private provider body" not in sent["text"]


@pytest.mark.parametrize("last_response, recovers", [
    ({"tool_calls": ["alpha"]}, True), (LLMRequestError(503), False), ({"tool_calls": []}, False),
])
async def test_night_retries_only_report_terminal_failure(sleep_env, monkeypatch, last_response, recovers):
    session = sleep_env.begin_sleep()
    report = AsyncMock()
    monkeypatch.setattr(processes, "report_llm_failure", report)
    llm = SimpleNamespace(generate=AsyncMock(side_effect=[LLMRequestError(503), last_response]))
    monkeypatch.setattr(processes,"MAX_GENERATION_ITERATIONS",2)
    if recovers:
        last_response["tool_calls"] = [sleep_env.call("skip_diary")]
    ok, _ = await processes._verified(session, "diary_analysis","alpha",llm,object(),
        [{"function":{"name":"skip_diary"}}],"instructions",[],AsyncMock(return_value=None))
    assert ok == recovers
    assert report.await_count == (0 if recovers else 1)


async def test_dashboard_recent_turns_link_to_newest_readable_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(config.settings, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(pipeline, "LOG_DIR", str(tmp_path))
    for i in range(7):
        path = tmp_path / f"pipeline_{i}.json"
        data = {"success": i != 5, "user_message": "alpha message"}
        if i == 5:
            data.update(trigger={"kind": "notification"}, timing={"total_ms": 0})
        path.write_text(json.dumps(data) if i < 6 else "{", encoding="utf-8")
        os.utime(path, (i + 1, i + 1))

    overview = await dashboard.get_dashboard()
    assert [turn.filename for turn in overview.recent_turns] == [
        f"pipeline_{i}.json" for i in (5, 4, 3, 2, 1)
    ]
    first = overview.recent_turns[0]
    assert first.kind == "notification" and not first.success and first.duration_seconds == 0
    assert overview.recent_turns[1].duration_seconds is None
    assert "alpha message" not in overview.model_dump_json()
    assert (await pipeline.get_pipeline_log(first.filename)).filename == first.filename
