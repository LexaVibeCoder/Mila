"""
Pipeline API — browse and view pipeline execution logs.
"""

import asyncio
import sys
import os
import json
import re
from contextlib import closing
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from fastapi import APIRouter, Depends, Query, HTTPException, Request, Response
from Mila_observatory.auth import is_auth_enabled, require_auth, resolve_host
from Mila_observatory.models import (
    PipelineLogItem, PipelineLogListResponse, PipelineLogDetailResponse,
    PipelineChatItem, PipelineChatsResponse, PipelineActivityResponse
)
from Mila_observatory.api.group_pipeline import group_turns
from config import settings
from core.local_time import local_iso, now_local
from core.media import describe_message_content
from core.pipeline_logs import pipeline_log_files

router = APIRouter(tags=["pipeline"])

LOG_DIR = settings.LOG_DIR


def _resolve_display_names(pairs: list) -> dict:
    """Map chat_id -> human-readable name as shown in Telegram.

    Reads chats.chat_name (written by core/queue.py from Telegram chat
    titles / sender names), falling back to users.preferred_name/user_name
    by user_id. Never raises — returns {} if the DB is unavailable.
    """
    try:
        import sqlite3
        db_path = settings.SQLITE_PATH
        if not os.path.isabs(db_path):
            root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            db_path = os.path.join(root, db_path)
        if not os.path.exists(db_path):
            return {}
        conn = sqlite3.connect(db_path, timeout=30.0)
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            cur = conn.cursor()
            chat_names = {str(r[0]): (r[1] or "") for r in cur.execute("SELECT chat_id, chat_name FROM chats")}
            user_names: dict = {}
            try:
                for uid, pref, uname in cur.execute("SELECT user_id, preferred_name, user_name FROM users"):
                    user_names[str(uid)] = pref or uname or ""
            except Exception:
                pass
        finally:
            conn.close()
        out: dict = {}
        for chat_id, user_id in pairs:
            name = chat_names.get(str(chat_id), "") or ""
            if not name and user_id:
                name = user_names.get(str(user_id), "") or ""
            out[str(chat_id)] = name
        return out
    except Exception:
        return {}


@router.get("/api/pipeline/logs", response_model=PipelineLogListResponse)
async def list_pipeline_logs(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    success_only: Optional[bool] = Query(None, description="Filter by success"),
    chat_id: Optional[str] = Query(None, description="Filter by chat_id"),
):
    """List pipeline execution logs."""
    # Find all pipeline log files
    items_all = []
    for modified, filepath in pipeline_log_files(LOG_DIR):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                data = json.load(f)

            # Apply filters
            if success_only is not None:
                if data.get("success", True) != success_only:
                    continue

            file_chat_id = str(data.get("chat_id", "") or "")
            if chat_id is not None and chat_id != "":
                if file_chat_id != chat_id:
                    continue

            filename = os.path.basename(filepath)
            timestamp = local_iso(data.get("timestamp", ""), naive_utc=False)
            user_message = data.get("user_message", "")
            success = data.get("success", True)
            error = data.get("error")
            timing = data.get("timing", {})
            actions = data.get("actions", [])
            iterations = (timing or {}).get("iterations", 0)
            if isinstance(iterations, str):
                try:
                    iterations = int(iterations)
                except (ValueError, TypeError):
                    iterations = 0

            items_all.append({
                "_saved_ns": modified,
                "filename": filename,
                "timestamp": timestamp,
                "user_message": user_message[:200] if user_message else "",
                "chat_id": file_chat_id,
                "user_id": str(data.get("user_id", "") or ""),
                "success": success,
                "error": error,
                "timing": timing,
                "actions_count": len(actions),
                "iterations": iterations,
            })
        except (json.JSONDecodeError, IOError) as e:
            continue

    # Resolve human-readable chat names (as shown in Telegram) in one DB pass
    display_names = _resolve_display_names(
        [(it["chat_id"], it["user_id"]) for it in items_all]
    )
    for it in items_all:
        it["display_name"] = display_names.get(it["chat_id"], "")
    groups = await asyncio.to_thread(group_turns, chat_id or None)
    for it in groups:
        if success_only is None or it["group"]["status"] == ("success" if success_only else "error"):
            items_all.append(it)
    # Merge before pagination. File mtime remains authoritative for old local
    # logs, including those from before a change of time zone.
    items_all.sort(key=lambda it: it["_saved_ns"], reverse=True)
    total = len(items_all)
    offset = (page - 1) * limit
    items = [PipelineLogItem(**it) for it in items_all[offset:offset + limit]]

    return PipelineLogListResponse(
        items=items,
        total=total,
        page=page,
        limit=limit,
    )


@router.get("/api/pipeline/chats", response_model=PipelineChatsResponse)
async def list_pipeline_chats():
    """List chats that have pipeline logs, with message counts."""
    chats: dict[str, dict] = {}
    for modified, filepath in pipeline_log_files(LOG_DIR):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                data = json.load(f)
            file_chat_id = str(data.get("chat_id", "") or "")
            if not file_chat_id:
                file_chat_id = "(unknown)"
            timestamp = local_iso(str(data.get("timestamp", "") or ""), naive_utc=False)
            user_message = str(data.get("user_message", "") or "")
            user_id = str(data.get("user_id", "") or "")
            entry = chats.get(file_chat_id)
            if entry is None:
                chats[file_chat_id] = {
                    "_saved_ns": modified,
                    "chat_id": file_chat_id,
                    "user_id": user_id,
                    "count": 1,
                    "last_timestamp": timestamp,
                    "last_message": user_message[:120],
                }
            else:
                entry["count"] += 1
                # files are sorted newest first, so first seen is the latest
                if not entry.get("user_id") and user_id:
                    entry["user_id"] = user_id
        except (json.JSONDecodeError, IOError):
            continue

    names = _resolve_display_names([(c["chat_id"], c["user_id"]) for c in chats.values()])
    for chat in chats.values():
        chat["display_name"] = names.get(chat["chat_id"], "")
    for turn in await asyncio.to_thread(group_turns):
        cid = turn["chat_id"]
        if cid not in chats:
            chats[cid] = {
                "_saved_ns": turn["_saved_ns"], "chat_id": cid, "display_name": turn["display_name"],
                "group": turn["group"], "last_timestamp": turn["timestamp"], "count": 0,
            }
        chats[cid]["count"] += 1
    ordered = sorted(chats.values(), key=lambda c: c["_saved_ns"], reverse=True)
    items = [PipelineChatItem(**chat) for chat in ordered]
    return PipelineChatsResponse(items=items, total=len(items))


def _allow_group_details(request):
    # With a password the route dependency has verified the credentials.
    # Otherwise require a direct local connection, not a proxied/public bind.
    if not request:
        return False
    if is_auth_enabled():
        return True
    local = {"127.0.0.1", "::1", "localhost"}
    return (resolve_host() in local and request.client is not None
            and request.client.host in local and request.url.hostname in local
            and not any(h.startswith(("forwarded", "x-forwarded-", "x-real-ip")) for h in request.headers))


def _current_activity() -> PipelineActivityResponse:
    """The same bounded live projection as the model, not an old request log."""
    from core import db
    from core.action_journal import get_journal_context

    now = now_local()
    with closing(db.get_conn()) as conn:
        conn.execute("BEGIN")
        text = get_journal_context(now=now, conn=conn, include_dialogue=True, owner=True)
    return PipelineActivityResponse(as_of=now.isoformat(timespec="seconds"),
                                    entries=text.splitlines() if text else [])


@router.get("/api/pipeline/activity", response_model=PipelineActivityResponse,
            dependencies=[Depends(require_auth)])
async def get_pipeline_activity(request: Request, response: Response):
    """Owner-only live activity. Never include it in scoped diagnostic logs."""
    if not _allow_group_details(request):
        raise HTTPException(status_code=403,
                            detail="Откройте Обсерваторию локально или настройте пароль панели.",
                            headers={"Cache-Control": "private, no-store"})
    response.headers["Cache-Control"] = "private, no-store"
    return await asyncio.to_thread(_current_activity)


@router.get("/api/pipeline/logs/{filename}", response_model=PipelineLogDetailResponse,
            dependencies=[Depends(require_auth)])
async def get_pipeline_log(filename: str, request: Request = None, response: Response = None):
    """Get full details of a specific pipeline log."""
    # Sanitize filename to prevent path traversal
    if ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="Invalid filename")

    if filename.startswith("group_"):
        match = re.fullmatch(r"group_([0-9a-f]{32})", filename)
        if response is not None:
            response.headers["Cache-Control"] = "private, no-store"
        rows = await asyncio.to_thread(
            group_turns, selected=match[1], include_details=_allow_group_details(request)
        ) if match else []
        if len(rows) != 1:
            raise HTTPException(status_code=404, detail="Log not found")
        data = rows[0]
        data.pop("_saved_ns")
        return _pipeline_detail(filename, data)

    filepath = os.path.join(LOG_DIR, filename)
    if not os.path.exists(filepath):
        raise HTTPException(status_code=404, detail="Log not found")

    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        return _pipeline_detail(filename, data)
    except (json.JSONDecodeError, IOError) as e:
        raise HTTPException(status_code=500, detail=f"Failed to read log: {str(e)}")


def _pipeline_detail(filename, data):
    _sanitize_multimodal_messages(data)
    if data.get("timestamp"):
        data["timestamp"] = local_iso(data["timestamp"], naive_utc=False)
    prompt = data.get("system_prompt")
    for request in data.get("llm_iterations") or []:
        if prompt is None:
            break
        if request.get("system_prompt") is not None:
            prompt = request["system_prompt"]
        elif request.get("system_prompt_diff"):
            prompt = _apply_prompt_diff(prompt, request["system_prompt_diff"])
        request["system_prompt"] = prompt
    if "raw_llm_responses" not in data:
        data["raw_llm_responses"] = [
            iteration["response"] for iteration in data.get("llm_iterations", [])
            if "response" in iteration
        ]
    return PipelineLogDetailResponse(filename=filename, data=data)


def _apply_prompt_diff(prompt: str, diff: str) -> str | None:
    """Rebuild the next prompt from the unified diff written by the pipeline."""
    original = prompt.split("\n")
    result = []
    cursor = 0
    lines = diff.split("\n")
    if len(lines) < 3 or not lines[2].startswith("@@ "):
        return None
    for line in lines[2:]:
        if line.startswith("@@ "):
            header = re.fullmatch(r"@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@", line)
            if not header:
                return None
            start = int(header[1]) - (header[2] != "0")
            if not cursor <= start <= len(original):
                return None
            result.extend(original[cursor:start])
            cursor = start
            continue
        marker, value = line[:1], line[1:]
        if marker not in (" ", "-", "+"):
            return None
        if marker != "+":
            if cursor >= len(original) or original[cursor] != value:
                return None
            cursor += 1
        if marker != "-":
            result.append(value)
    result.extend(original[cursor:])
    return "\n".join(result)


def _sanitize_multimodal_messages(data: dict) -> None:
    """Normalize content in legacy logs and in iteration changes."""
    requests = data.get("llm_iterations") or []
    batches = [data.get("llm_messages")]
    for request in requests:
        delta = request.get("context_delta") or {}
        batches.append(delta.get("added_messages"))
    for messages in batches:
        if isinstance(messages, list):
            for message in messages:
                if isinstance(message, dict) and "content" in message:
                    message["content"] = describe_message_content(message["content"])
