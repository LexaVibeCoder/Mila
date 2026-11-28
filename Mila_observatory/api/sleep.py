"""
Sleep API — control Mila's sleep/reflection cycle.
"""

import sys
import os
from datetime import datetime, timezone
from typing import Annotated, Literal, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, NaiveDatetime

from Mila_observatory.models import LocalTimestamp
from Mila_observatory.runtime import runtime_config
from Mila_observatory.api.dashboard import add_event
from core.local_time import local_zone
from core.sleep.manager import (
    start_sleep, wake_up, get_sleep_status, is_sleeping, get_pending_messages_count
)
from core.diary.manager import get_diary_entry_count
from core.sleep.state import get_active_dialogs_detail, reschedule_wake

router = APIRouter(tags=["sleep"])


# ─── Request Models ────────────────────────────────────────────

class SleepStartRequest(BaseModel):
    duration_minutes: Optional[int] = Field(None, ge=0, description="Duration in minutes. None = sleep until manually woken")
    triggered_by: str = Field("manual", description="manual or automatic")


class SleepResponse(BaseModel):
    success: bool
    message: str
    session_id: Optional[str] = None
    duration_minutes: Optional[int] = None


class SleepWakeRequest(BaseModel):
    session_id: str
    mode: Literal["keep", "rollback"]


class SleepDeadlineRequest(BaseModel):
    session_id: str
    scheduled_end_at: NaiveDatetime | None = Field(description="Wake time in Mila's timezone, or null")


class SleepStatusResponse(BaseModel):
    state: str
    session_id: Optional[str] = None
    current_stage: str = "idle"
    progress_pct: float = 0.0
    started_at: Optional[LocalTimestamp] = None
    scheduled_end_at: Optional[LocalTimestamp] = None
    completed_at: Optional[LocalTimestamp] = None
    triggered_by: str = "manual"
    error_message: Optional[str] = None
    queue_count: int = 0
    elapsed_seconds: Optional[float] = None
    remaining_seconds: Optional[float] = None
    in_progress: bool = False
    processes: dict[str, str] = Field(default_factory=dict)
    wake_requested: bool = False


class SleepEstimateResponse(BaseModel):
    """Estimated sleep duration based on current data volume."""
    diary_entries: int = 0
    active_dialogs: int = 0
    total_messages: int = 0
    estimated_minutes: int = 0
    breakdown: dict = Field(default_factory=dict)


class SleepConfig(BaseModel):
    start_hour: Annotated[int, Field(ge=0, le=23, strict=True)] | None = None
    start_minute: int = Field(0, ge=0, le=59, strict=True)
    end_hour: Annotated[int, Field(ge=0, le=23, strict=True)] | None = None
    end_minute: int = Field(0, ge=0, le=59, strict=True)
    forced_awake: bool = False
    save_processed: bool = False


# ─── Endpoints ─────────────────────────────────────────────────

@router.post("/api/sleep/start", response_model=SleepResponse)
async def api_start_sleep(request: SleepStartRequest):
    """Start a sleep session."""
    if is_sleeping():
        raise HTTPException(status_code=409, detail="Mila is already sleeping")
    result = await start_sleep(
        duration_minutes=request.duration_minutes,
        triggered_by=request.triggered_by
    )
    
    if result["success"]:
        add_event("sleep", f"Sleep started (session: {result['session_id'][:8]}...)" + 
                  (f", duration: {request.duration_minutes} min" if request.duration_minutes else ""))
    
    return SleepResponse(
        success=result["success"],
        message=result["message"],
        session_id=result.get("session_id"),
        duration_minutes=request.duration_minutes
    )


@router.post("/api/sleep/wake", response_model=SleepResponse)
async def api_wake_up(request: SleepWakeRequest | None = None):
    """Request wake in the process that owns the sleep session."""
    result = await wake_up(request.session_id, request.mode) if request else await wake_up()
    
    if result["success"]:
        add_event("wake", result["message"])
    
    return SleepResponse(
        success=result["success"],
        message=result["message"]
    )


@router.get("/api/sleep/status", response_model=SleepStatusResponse)
async def api_sleep_status():
    """Get current sleep status."""
    return SleepStatusResponse(**get_sleep_status())


@router.put("/api/sleep/deadline", response_model=SleepStatusResponse)
async def api_reschedule_wake(request: SleepDeadlineRequest):
    """Set the current session's planned wake time or wait for manual wake."""
    deadline = None
    if request.scheduled_end_at is not None:
        zone = local_zone()
        wall_time = request.scheduled_end_at
        local_time = wall_time.replace(tzinfo=zone)
        deadline = local_time.astimezone(timezone.utc)
        if deadline.astimezone(zone).replace(tzinfo=None) != wall_time:
            raise HTTPException(422, "Это время пропущено при переводе часов")
        if deadline <= datetime.now(timezone.utc):
            raise HTTPException(422, "Плановое пробуждение должно быть в будущем")
    if not reschedule_wake(request.session_id, deadline):
        raise HTTPException(409, "Сеанс или фаза сна изменились")
    return SleepStatusResponse(**get_sleep_status())


@router.get("/api/sleep/estimate", response_model=SleepEstimateResponse)
async def api_sleep_estimate():
    """
    Estimate how long sleep/reflection will take based on current data volume.
    
    Calculation:
    - Diary analysis: ~15s per entry (LLM read + think + verify)
    - Dialog summarization: ~20s per active dialog
    - User fact extraction: ~25s per active dialog
    - Overhead: 30s for commit + orchestration
    
    Returns estimated minutes rounded up to nearest minute.
    """
    diary_count = get_diary_entry_count()
    dialogs = get_active_dialogs_detail()
    dialog_count = len(dialogs)
    total_messages = sum(d.get("message_count", 0) for d in dialogs)
    
    # Time estimates in seconds per unit
    DIARY_SEC_PER_ENTRY = 15
    DIALOG_SUMMARIZE_SEC = 20
    FACT_EXTRACT_SEC = 25
    OVERHEAD_SEC = 30
    
    # Diary analysis time
    diary_time = diary_count * DIARY_SEC_PER_ENTRY
    
    # Dialog summarization time
    dialog_time = dialog_count * DIALOG_SUMMARIZE_SEC
    
    # Fact extraction time
    fact_time = dialog_count * FACT_EXTRACT_SEC
    
    total_seconds = diary_time + dialog_time + fact_time + OVERHEAD_SEC
    estimated_minutes = max(1, round(total_seconds / 60))
    
    return SleepEstimateResponse(
        diary_entries=diary_count,
        active_dialogs=dialog_count,
        total_messages=total_messages,
        estimated_minutes=estimated_minutes,
        breakdown={
            "diary_analysis_sec": diary_time,
            "dialog_summarization_sec": dialog_time,
            "fact_extraction_sec": fact_time,
            "overhead_sec": OVERHEAD_SEC,
            "total_sec": total_seconds,
        }
    )


@router.get("/api/sleep/config", response_model=SleepConfig)
async def api_get_sleep_config():
    """Get current sleep configuration from runtime."""
    config = runtime_config.get("sleep", {})
    return SleepConfig(**{**config, "save_processed": runtime_config.get("diary.save_processed", False)})


@router.get("/api/sleep/queue-count")
async def api_queue_count():
    """Get count of queued messages."""
    return {"count": get_pending_messages_count()}


@router.post("/api/sleep/config")
async def api_sleep_config(request: SleepConfig):
    """Update sleep configuration."""
    data = request.model_dump(exclude_unset=True)
    for boundary in ("start", "end"):
        if f"{boundary}_hour" in data:
            data.setdefault(f"{boundary}_minute", 0)
    updates = {
        ("diary" if key == "save_processed" else "sleep") + f".{key}": value
        for key, value in data.items()
    }
    if updates:
        runtime_config.update(updates)
    
    add_event("config", f"Sleep config updated: {data}")
    return {"success": True, "message": "Sleep config updated"}
