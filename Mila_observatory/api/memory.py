"""
Memory API — CRUD for memories, search, FAISS rebuild/health.
"""

import asyncio
import sys
import os
import uuid
from contextlib import ExitStack, closing
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from fastapi import APIRouter, HTTPException, Query
from Mila_observatory.models import (
    MemoryItem, MemoryListResponse, MemoryCreateRequest, MemoryUpdateRequest,
    MemoryReviewStatus, MemoryUserGroup,
)
from Mila_observatory.api.dashboard import add_event
from core.db import (
    get_conn as get_mila_conn,
    get_memory as db_get_memory,
)
from core.memory.indexer import get_indexer
from core.llm.alerts import report_llm_failure
from core.memory.fact_review import review_stored_facts
from core.sleep.manager import claim_sleep_owner
from core.sleep.processes import _create_verifier_llm
from core.sleep.state import SleepState, get_state

router = APIRouter(tags=["memory"])
_review_status = MemoryReviewStatus()
_review_task: asyncio.Task | None = None


def _to_item(d: dict) -> MemoryItem:
    faiss_id = d.get("faiss_id")
    return MemoryItem(
        mem_id=d.get("mem_id", ""),
        user_id=str(d.get("user_id", "")),
        content=d.get("content", "") or "",
        type=d.get("type") or "fact",
        tag=d.get("tag"),
        importance=d.get("importance", 0.5),
        confidence=d.get("confidence", 0.5),
        source_chat_id=d.get("source_chat_id"),
        source_message_id=d.get("source_message_id"),
        created_at=d.get("time") or d.get("created_at"),
        last_accessed_at=d.get("last_accessed_at"),
        faiss_id=faiss_id,
        indexed=faiss_id is not None,
    )


@router.get("/api/memory", response_model=MemoryListResponse)
async def list_memories(
    query: Optional[str] = Query(None, description="Search text"),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    category: Optional[str] = Query(None, description="Filter by type/tag"),
    user_id: Optional[str] = Query(None, description="Filter by memory owner"),
):
    """List memories with optional search and filtering."""
    conn = get_mila_conn()
    cur = conn.cursor()

    conditions = []
    params = []

    if query:
        conditions.append("content LIKE ?")
        params.append(f"%{query}%")
    if category:
        conditions.append("(type = ? OR tag LIKE ?)")
        params.extend([category, f"%{category}%"])
    if user_id is not None:
        conditions.append("user_id = ?")
        params.append(user_id)

    where = "WHERE " + " AND ".join(conditions) if conditions else ""

    cur.execute(f"SELECT COUNT(*) as cnt FROM private_memories {where}", params)
    total = cur.fetchone()["cnt"]

    offset = (page - 1) * limit
    cur.execute(
        f"SELECT * FROM private_memories {where} ORDER BY time DESC, mem_id LIMIT ? OFFSET ?",
        params + [limit, offset]
    )
    rows = cur.fetchall()
    conn.close()

    return MemoryListResponse(
        items=[_to_item(dict(r)) for r in rows],
        total=total, page=page, limit=limit,
    )


@router.get("/api/memory/users", response_model=list[MemoryUserGroup])
async def list_memory_users():
    """List owners and counts across the complete memory, before pagination."""
    with closing(get_mila_conn()) as conn:
        rows = conn.execute("""
            SELECT m.user_id,
                   coalesce(nullif(u.preferred_name, ''), nullif(u.user_name, ''),
                            CASE WHEN m.user_id='user' THEN 'Общая память' ELSE m.user_id END)
                       AS display_name,
                   count(*) AS count
            FROM private_memories m LEFT JOIN users u ON u.user_id=m.user_id
            GROUP BY m.user_id
            ORDER BY display_name COLLATE NOCASE, m.user_id
        """).fetchall()
    return [MemoryUserGroup(**dict(row)) for row in rows]


async def _run_memory_review(verifier):
    global _review_status
    try:
        result = await review_stored_facts(verifier)
    except Exception as exc:
        _review_status = MemoryReviewStatus(
            status="failed", error="Ревизия прервана. Проверьте журнал Observatory и настройки ночной модели.",
        )
        await report_llm_failure("Ревизия фактов из Observatory", exc)
    else:
        _review_status = MemoryReviewStatus(status="completed", **result)
        add_event("memory_review", f"Facts reviewed: {result['reviewed']}, "
                  f"removed: {result['removed']}, shortened: {result['shortened']}")


@router.get("/api/memory/review", response_model=MemoryReviewStatus)
async def get_memory_review():
    """Return the current or last manual review in this Observatory process."""
    return _review_status


@router.post("/api/memory/review", response_model=MemoryReviewStatus, status_code=202)
async def start_memory_review():
    """Start one background review of stored facts with the night verifier."""
    global _review_status, _review_task
    if _review_task is not None and not _review_task.done():
        raise HTTPException(status_code=409, detail="Ревизия памяти уже идёт.")
    with ExitStack() as owner:
        if not claim_sleep_owner(owner) or get_state() != SleepState.AWAKE:
            raise HTTPException(status_code=409, detail="Ревизия недоступна, пока идёт сон или другая ревизия.")
        try:
            verifier = _create_verifier_llm()
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Проверьте подключение ночной модели.") from exc
        _review_status = MemoryReviewStatus(status="running")
        _review_task = asyncio.create_task(_run_memory_review(verifier))
        lock = owner.pop_all()
        _review_task.add_done_callback(lambda _: lock.close())
    return _review_status


@router.get("/api/memory/health")
async def memory_index_health():
    """Index/SQLite consistency check (M2).

    ``consistent`` is true when FAISS ntotal == indexable DB rows == rows
    with a non-NULL faiss_id.
    """
    return {"success": True, **get_indexer().health()}


@router.get("/api/memory/{mem_id}", response_model=MemoryItem)
async def get_memory(mem_id: str):
    """Get a single memory by ID."""
    d = db_get_memory(mem_id)
    if not d or not d.get('private_origin', 1) or d.get('fact_status', 'current') != 'current':
        raise HTTPException(status_code=404, detail="Memory not found")
    from core.db import is_test_user_id
    if is_test_user_id(d.get("user_id")) and (d.get("source_chat_id") or d.get("source_message_id")):
        raise HTTPException(status_code=404, detail="Memory not found")
    return _to_item(d)


@router.put("/api/memory/{mem_id}", response_model=MemoryItem)
async def update_memory(mem_id: str, req: MemoryUpdateRequest):
    """Update a memory; content changes are re-embedded and re-indexed."""
    update_dict = req.model_dump(exclude_none=True)
    if not update_dict:
        if not db_get_memory(mem_id):
            raise HTTPException(status_code=404, detail="Memory not found")
        raise HTTPException(status_code=400, detail="No fields to update")

    if not await get_indexer().update_memory(mem_id, update_dict):
        raise HTTPException(status_code=404, detail="Memory not found")

    add_event("memory_update", f"Memory {mem_id[:8]}... updated")
    return await get_memory(mem_id)


@router.delete("/api/memory/{mem_id}")
async def delete_memory(mem_id: str):
    """Delete a memory and its FAISS vector."""
    if not get_indexer().delete_memory(mem_id):
        raise HTTPException(status_code=404, detail="Memory not found")

    add_event("memory_delete", f"Memory {mem_id[:8]}... deleted")
    return {"success": True, "message": "Memory deleted"}


@router.post("/api/memory", response_model=MemoryItem)
async def create_memory(req: MemoryCreateRequest):
    """Create a memory through the shared indexer (insert + embed + FAISS).

    If embeddings are unavailable the row is still created with
    ``indexed=false`` and retried by the bot's maintenance loop (M7).
    """
    if not req.content.strip():
        raise HTTPException(status_code=422, detail="Memory content must not be empty")
    from core.db import is_test_user_id
    synthetic = is_test_user_id(req.user_id)
    if synthetic and req.source_chat_id:
        raise HTTPException(status_code=422, detail="A test fact cannot reference a Telegram chat")
    if synthetic:
        from core.test_chat.store import has_memory_identity
        if not has_memory_identity(req.user_id):
            raise HTTPException(status_code=404, detail="Тестовый собеседник не найден.")
    indexer = get_indexer()
    requested_id = str(uuid.uuid4())
    mem_id, indexed = await indexer.add_memory(
        user_id=req.user_id,
        content=req.content,
        importance=req.importance,
        tags=[req.tag] if req.tag else None,
        source_chat_id=req.source_chat_id,
        mem_id=requested_id,
        memory_type=req.type or "fact",
    )
    if mem_id == requested_id:
        add_event("memory_create",
                  (f"Test memory created (indexed={indexed})" if synthetic else
                   f"Memory created: {req.content[:50]}... (indexed={indexed})"))
    return await get_memory(mem_id)


@router.post("/api/memory/rebuild-faiss")
async def rebuild_faiss():
    """Rebuild the memory FAISS index from all memories in SQLite."""
    try:
        result = await get_indexer().rebuild()
        add_event("faiss_rebuild",
                  f"FAISS index rebuilt: {result.get('count', 0)} vectors")
        return result
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"FAISS rebuild failed: {str(e)}")
