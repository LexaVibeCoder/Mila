"""
Dashboard API — system status, stats, and recent events.
"""

import sys
import os
import asyncio
import json
import math
import time
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from fastapi import APIRouter
from Mila_observatory.models import StatusResponse, DashboardResponse, TurnLatency, RecentTurn, PresenceInfo
from Mila_observatory.runtime import runtime_config
from Mila_observatory.llm_manager import llm_manager
from core.db import get_conn as get_mila_conn
from config import settings
from core.local_time import local_iso, now_local
from core.pipeline_logs import PIPELINE_LOG_LIMIT, pipeline_log_files

router = APIRouter(tags=["dashboard"])

# Track server start time
SERVER_START_TIME = time.monotonic()

# Simple event log (in-memory, recent events only)
_recent_events: list = []


def add_event(event_type: str, description: str):
    """Add an event to the recent events log."""
    _recent_events.append({
        "timestamp": now_local().isoformat(),
        "type": event_type,
        "description": description,
    })
    # Keep only last 50 events
    if len(_recent_events) > 50:
        _recent_events.pop(0)


@router.get("/api/status", response_model=StatusResponse)
async def get_status():
    """Get basic system status."""
    uptime = time.monotonic() - SERVER_START_TIME

    # Count messages and memories
    messages_total = 0
    memories_total = 0
    try:
        conn = get_mila_conn()
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) as cnt FROM private_chunks")
        row = cur.fetchone()
        messages_total = row["cnt"] if row else 0

        cur.execute("SELECT COUNT(*) as cnt FROM memories")
        row = cur.fetchone()
        memories_total = row["cnt"] if row else 0
        conn.close()
    except Exception:
        pass

    # Get last activity
    last_activity = None
    try:
        conn = get_mila_conn()
        cur = conn.cursor()
        cur.execute("SELECT MAX(time_start) as last FROM private_chunks")
        row = cur.fetchone()
        last_activity = row["last"] if row and row["last"] else None
        conn.close()
    except Exception:
        pass

    # Get current model from runtime config
    model = runtime_config.get("llm.model")
    if not model:
        model = llm_manager.get_main_params().get("model", "")

    # Check sleep state
    try:
        from core.sleep.state import get_state
        sleep_state = get_state().value
        is_sleeping = sleep_state == "sleeping" or sleep_state == "committing"
    except Exception:
        is_sleeping = False

    # Current Mila presence (rest/dialog/working/sleep) — never fails the status
    presence = None
    try:
        from core.presence import get_presence
        p = get_presence()
        presence = PresenceInfo(
            state=p.get("state", "rest"),
            focus_chat_id=p.get("focus_chat_id"),
            focus_user_name=p.get("focus_user_name"),
            note=p.get("note", ""),
            updated_at=p.get("updated_at"),
        )
    except Exception:
        presence = None

    return StatusResponse(
        status="online",
        uptime=uptime,
        model=model,
        messages_total=messages_total,
        memories_total=memories_total,
        last_activity=last_activity,
        sleep_mode=is_sleeping,
        runtime_config_version=1,
        presence=presence,
    )


@router.get("/api/presence", response_model=PresenceInfo)
async def get_presence_state():
    """Get Mila's current presence state."""
    try:
        from core.presence import get_presence
        p = get_presence()
        return PresenceInfo(
            state=p.get("state", "rest"),
            focus_chat_id=p.get("focus_chat_id"),
            focus_user_name=p.get("focus_user_name"),
            note=p.get("note", ""),
            updated_at=p.get("updated_at"),
        )
    except Exception:
        return PresenceInfo()


@router.get("/api/events", response_model=list)
async def get_events(limit: int = 10):
    """Get recent system events."""
    return _recent_events[-limit:]


def _duration_seconds(timing: dict) -> float | None:
    for key in ("proactive_total_ms", "total_ms", "total"):
        raw = timing.get(key)
        if isinstance(raw, str) and key == "total":
            raw = raw.removesuffix("s")
        if isinstance(raw, bool) or raw is None:
            continue
        try:
            seconds = float(raw)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(seconds) and seconds >= 0:
            return seconds if key == "total" else seconds / 1000
    return None


@lru_cache(maxsize=PIPELINE_LOG_LIMIT * 2)
def _turn_summary(path: Path, mtime_ns: int) -> RecentTurn | None:
    # Keep only display metadata across polls. Changing a file invalidates its entry.
    try:
        with path.open(encoding="utf-8") as file:
            data = json.load(file)
        if not isinstance(data, dict):
            return None
        trigger = data.get("trigger")
        kind = trigger.get("kind") if isinstance(trigger, dict) else None
        if kind not in ("message", "notification", "proactive"):
            kind = "proactive" if data.get("proactive") else "turn"
        timing = data.get("timing")
        return RecentTurn(
            filename=path.name, timestamp=local_iso(str(data.get("timestamp") or ""), naive_utc=False),
            kind=kind, success=data.get("success", True),
            duration_seconds=_duration_seconds(timing) if isinstance(timing, dict) else None,
        )
    except (OSError, ValueError):
        return None


def _turn_overview() -> tuple[TurnLatency, list[RecentTurn]]:
    files = pipeline_log_files(settings.LOG_DIR)[:PIPELINE_LOG_LIMIT]
    turns = [turn for mtime, path in files if (turn := _turn_summary(path, mtime)) is not None]
    samples = sorted(turn.duration_seconds for turn in turns if turn.duration_seconds is not None)
    recent = turns[:5]
    if not samples:
        return TurnLatency(), recent

    def percentile(fraction):
        index = (len(samples) - 1) * fraction
        lower = math.floor(index)
        return samples[lower] + (samples[math.ceil(index)] - samples[lower]) * (index - lower)

    return TurnLatency(count=len(samples), p50_seconds=percentile(.50), p95_seconds=percentile(.95)), recent


@router.get("/api/dashboard", response_model=DashboardResponse)
async def get_dashboard():
    """Get full dashboard data."""
    status = await get_status()
    events = _recent_events[-10:]
    latency, turns = await asyncio.to_thread(_turn_overview)
    return DashboardResponse(
        status=status,
        recent_events=events,
        turn_latency=latency,
        recent_turns=turns,
    )
