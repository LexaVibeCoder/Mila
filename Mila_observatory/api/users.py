"""
Users API — list users Mila has talked to, manage relationship
(sentiment / relationship_type / names) and inspect per-user
memory and dialog history.
"""

import asyncio
import json
import sys
import os
from contextlib import closing
from datetime import datetime, timezone
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from fastapi import APIRouter, HTTPException, Query
from Mila_observatory.models import (
    AttitudeHistoryResponse,
    AttitudePoint,
    MemoryCreateRequest,
    MemoryItem,
    MemoryListResponse,
    PortraitUpdateRequest,
    SavedPortrait,
    UserChatInfo,
    UserDetailResponse,
    UserItem,
    UserListResponse,
    UserMemoryCreateRequest,
    UserMessageItem,
    UserMessageListResponse,
    UserUpdateRequest,
)
from Mila_observatory.api.dashboard import add_event
from Mila_observatory.api.memory import create_memory
from core.chat_activity import chat_activity
from core.chat_deletion import ChatCleanupError, ChatDeletionConflict, USER_CHATS, delete_chat, delete_peer, peer_exists
from core.db import (
    get_conn as get_mila_conn,
    record_attitude,
    get_bot_user_id,
)
from core.relationships import PINNED, incoming_count, relationship_tier
from core.local_time import now_local
from core.memory.portraits import apply_portrait, get_portrait
from core.sleep.portraits import generate_portrait_items, get_portrait_peer, prepare_portrait
from core.sleep.state import SleepState, get_current_state

router = APIRouter(tags=["users"])


def _display_name(row: dict) -> str:
    return row.get("preferred_name") or row.get("user_name") or f"user {str(row.get('user_id', ''))[:8]}"


def _is_empty_profile(profile: dict, stats: dict) -> bool:
    """True for rows with no data and no manually filled profile fields.

    ``ensure_user_exists`` used to leave such rows behind when a staged
    memory was rolled back. They are not users Mila has communicated with.
    """
    return (
        stats.get("messages_count", 0) == 0
        and stats.get("memories_count", 0) == 0
        and stats.get("chats_count", 0) == 0
        and not profile.get("preferred_name")
        and not profile.get("user_name")
        and not profile.get("appearance_description")
    )


def _user_item(row: dict, stats: dict) -> UserItem:
    sentiment = row.get("sentiment", 0.0)
    try:
        sentiment = float(sentiment) if sentiment is not None else 0.0
    except (TypeError, ValueError):
        sentiment = 0.0
    tier = relationship_tier(sentiment, row.get("relationship_type"), stats["incoming_count"])
    return UserItem(
        user_id=str(row.get("user_id", "")),
        display_name=_display_name(row),
        user_name=row.get("user_name"),
        preferred_name=row.get("preferred_name"),
        relationship_type=row.get("relationship_type") or "auto",
        sentiment=sentiment,
        closeness=tier.key,
        closeness_label=tier.label,
        appearance_description=row.get("appearance_description"),
        memories_count=stats.get("memories_count", 0),
        messages_count=stats.get("messages_count", 0),
        chats_count=stats.get("chats_count", 0),
        last_activity=stats.get("last_activity"),
    )


def _all_user_ids(cur) -> set[str]:
    """Collect profiles, known senders and private chats with only outgoing messages."""
    ids: set[str] = set()
    for table in ("users",):
        try:
            for r in cur.execute(f"SELECT user_id FROM {table}"):
                if r["user_id"]:
                    ids.add(str(r["user_id"]))
        except Exception:
            pass
    for table, col in (("private_chunks", "user_id"), ("memories", "user_id"), ("chat_members", "user_id")):
        try:
            for r in cur.execute(f"SELECT DISTINCT {col} FROM {table}"):
                if r[col]:
                    ids.add(str(r[col]))
        except Exception:
            pass
    for row in cur.execute("SELECT chat_id FROM chats WHERE chat_kind='private' AND chat_id!='' AND chat_id NOT GLOB '*[^0-9]*'"):
        ids.add(row["chat_id"])
    return ids


def _stats_for(cur, user_id: str) -> dict:
    stats = {"memories_count": 0, "messages_count": 0, "chats_count": 0, "last_activity": None}
    try:
        r = cur.execute("SELECT COUNT(*) c FROM private_memories WHERE user_id = ?", (user_id,)).fetchone()
        stats["memories_count"] = r["c"] if r else 0
    except Exception:
        pass
    try:
        r = cur.execute("SELECT COUNT(*) c FROM private_chunks WHERE user_id = ?", (user_id,)).fetchone()
        stats["messages_count"] = r["c"] if r else 0
    except Exception:
        pass
    stats["incoming_count"] = incoming_count(cur, user_id)
    stats["chats_count"] = cur.execute(
        f"SELECT COUNT(*) FROM ({USER_CHATS})", {"user_id": user_id},
    ).fetchone()[0]
    last = None
    try:
        r = cur.execute("SELECT MAX(time_start) m FROM private_chunks WHERE user_id = ?", (user_id,)).fetchone()
        last = r["m"] if r else None
    except Exception:
        pass
    try:
        r = cur.execute("SELECT MAX(time) m FROM private_memories WHERE user_id = ?", (user_id,)).fetchone()
        mem_last = r["m"] if r else None
        if mem_last and (not last or mem_last > last):
            last = mem_last
    except Exception:
        pass
    stats["last_activity"] = last
    return stats


def _get_profile(cur, user_id: str) -> Optional[dict]:
    try:
        r = cur.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if r:
            return dict(r)
        if user_id.isascii() and user_id.isdecimal():
            chat = cur.execute("SELECT chat_name FROM chats WHERE chat_kind='private' AND chat_id = ?", (user_id,)).fetchone()
            if chat:
                return {"user_id": user_id, "user_name": chat["chat_name"]}
        return None
    except Exception:
        return None


@router.get("/api/users", response_model=UserListResponse)
async def list_users(
    search: Optional[str] = Query(None, description="Filter by name or user_id"),
    sort: str = Query("last_activity", description="Sort: last_activity|messages|memories|name"),
):
    """List all users Mila has communicated with, with aggregated stats."""
    conn = get_mila_conn()
    try:
        cur = conn.cursor()
        ids = _all_user_ids(cur)
        own_id = get_bot_user_id()
        items: list[UserItem] = []
        for uid in ids:
            if own_id and str(uid) == str(own_id):
                continue
            profile = _get_profile(cur, uid)
            if profile and profile.get("actor_kind") in ("self", "bot"):
                continue
            if profile is None:
                profile = {"user_id": uid, "user_name": None, "preferred_name": None,
                           "relationship_type": "auto", "sentiment": 0.0,
                           "appearance_description": None}
            stats = _stats_for(cur, uid)
            if _is_empty_profile(profile, stats):
                continue
            items.append(_user_item(profile, stats))
    finally:
        conn.close()

    if search:
        q = search.strip().lower()
        items = [u for u in items
                 if q in (u.display_name or "").lower() or q in u.user_id.lower()]

    if sort == "messages":
        items.sort(key=lambda u: u.messages_count, reverse=True)
    elif sort == "memories":
        items.sort(key=lambda u: u.memories_count, reverse=True)
    elif sort == "name":
        items.sort(key=lambda u: (u.display_name or "").lower())
    else:  # last_activity, newest first (None last)
        items.sort(key=lambda u: (u.last_activity is not None, u.last_activity or ""), reverse=True)

    return UserListResponse(items=items, total=len(items))


def _user_detail(user_id: str) -> UserDetailResponse:
    own_id = get_bot_user_id()
    if own_id and str(user_id) == str(own_id):
        raise HTTPException(status_code=404, detail="Mila's own account is not a user")
    conn = get_mila_conn()
    try:
        cur = conn.cursor()
        profile = _get_profile(cur, user_id)
        if profile is None:
            # Still show users known only from history
            ids = _all_user_ids(cur)
            if user_id not in ids:
                raise HTTPException(status_code=404, detail="User not found")
            profile = {"user_id": user_id, "user_name": None, "preferred_name": None,
                       "relationship_type": "auto", "sentiment": 0.0,
                       "appearance_description": None}
        stats = _stats_for(cur, user_id)
        item = _user_item(profile, stats)

        # Chats with names + counts
        chats: list[UserChatInfo] = []
        try:
            chat_names = {str(r["chat_id"]): (r["chat_name"] or "") for r in cur.execute("SELECT chat_id, chat_name FROM chats")}
        except Exception:
            chat_names = {}
        rows = cur.execute(f"""
            SELECT scope.chat_id, COUNT(c.chunk_id) AS messages_count, MAX(c.time_start) AS last_time
            FROM ({USER_CHATS}) AS scope LEFT JOIN private_chunks c ON c.chat_id=scope.chat_id
            GROUP BY scope.chat_id ORDER BY last_time DESC, scope.chat_id
        """, {"user_id": user_id})
        for row in rows:
            cid = row["chat_id"]
            chats.append(UserChatInfo(
                chat_id=cid,
                chat_name=chat_names.get(cid, ""),
                messages_count=row["messages_count"],
                last_time=row["last_time"],
            ))

        # Recent memories
        recent_memories: list[MemoryItem] = []
        try:
            for r in cur.execute(
                "SELECT * FROM private_memories WHERE user_id = ? ORDER BY time DESC LIMIT 10",
                (user_id,)).fetchall():
                d = dict(r)
                recent_memories.append(MemoryItem(
                    mem_id=d.get("mem_id", ""),
                    user_id=str(d.get("user_id", "")),
                    content=d.get("content", ""),
                    type=d.get("type", "fact"),
                    tag=d.get("tag"),
                    importance=d.get("importance", 0.5),
                    confidence=0.5,
                    source_chat_id=d.get("source_chat_id"),
                    source_message_id=d.get("source_message_id"),
                    created_at=d.get("time"),
                    last_accessed_at=d.get("last_accessed_at"),
                ))
        except Exception:
            pass

        # Recent messages
        recent_messages = _recent_messages(cur, chat_names, user_id, limit=10)
        saved_portrait = get_portrait(conn, user_id)
    finally:
        conn.close()

    return UserDetailResponse(**item.model_dump(), chats=chats,
                              recent_memories=recent_memories,
                              recent_messages=recent_messages, saved_portrait=saved_portrait)


def _recent_messages(cur, chat_names: dict, user_id: str, limit: int, offset: int = 0) -> list[UserMessageItem]:
    out: list[UserMessageItem] = []
    try:
        cols = {r["name"] for r in cur.execute("PRAGMA table_info(chunks)").fetchall()}
        has_kind = "kind" in cols
        kind_sel = "kind" if has_kind else "'text' AS kind"
        rows = cur.execute(
            f"SELECT chunk_id, chat_id, content, {kind_sel}, time_start FROM private_chunks "
            f"WHERE user_id = ? ORDER BY time_start DESC LIMIT ? OFFSET ?",
            (user_id, limit, offset)).fetchall()
        for r in rows:
            d = dict(r)
            cid = str(d.get("chat_id") or "")
            content = d.get("content") or ""
            out.append(UserMessageItem(
                chunk_id=str(d.get("chunk_id") or ""),
                chat_id=cid,
                chat_name=chat_names.get(cid, ""),
                content=content[:500],
                kind=d.get("kind") or "text",
                time_start=d.get("time_start"),
            ))
    except Exception:
        pass
    return out


@router.get("/api/users/{user_id}", response_model=UserDetailResponse)
async def get_user(user_id: str):
    """Full user card: profile, attitude, chats, recent memory/messages."""
    return _user_detail(user_id)


@router.delete("/api/users/{user_id}/chats/{chat_id}")
async def delete_user_chat(user_id: str, chat_id: str):
    """Delete the entire local chat shown on a peer's card."""
    if user_id == get_bot_user_id() or user_id == "test-user" or user_id.startswith("test-user:"):
        raise HTTPException(status_code=404, detail="Чат не найден.")
    try:
        deleted = await asyncio.to_thread(delete_chat, user_id, chat_id)
    except ChatDeletionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ChatCleanupError as exc:
        raise HTTPException(status_code=503, detail="Очистка файлов чата прервалась. Повторите удаление.") from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Чат не найден.")
    add_event("chat_delete", "Чат удалён из Обсерватории")
    return {"success": True}


@router.delete("/api/users/{user_id}")
async def delete_user(user_id: str):
    """Forget one peer and remove their local private chat history."""
    try:
        deleted = await asyncio.to_thread(delete_peer, user_id)
    except ChatDeletionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ChatCleanupError as exc:
        raise HTTPException(status_code=503, detail="Очистка файлов прервалась. Повторите удаление.") from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Собеседник не найден.")
    add_event("user_delete", "Собеседник удалён из Обсерватории")
    return {"success": True}


@router.put("/api/users/{user_id}", response_model=UserDetailResponse)
async def update_user(user_id: str, req: UserUpdateRequest):
    """Update Mila's attitude and profile data for a user."""
    data = req.model_dump(exclude_none=True)
    if not data:
        raise HTTPException(status_code=400, detail="No fields to update")

    if "sentiment" in data:
        try:
            s = float(data["sentiment"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="sentiment must be a number")
        if not -1.0 <= s <= 1.0:
            raise HTTPException(status_code=400, detail="sentiment must be between -1 and 1")
        data["sentiment"] = s

    if "relationship_type" in data:
        rt = str(data["relationship_type"]).strip()
        if rt != "auto" and rt not in PINNED:
            raise HTTPException(status_code=400, detail="Invalid relationship_type")
        data["relationship_type"] = rt

    for key in ("user_name", "preferred_name", "appearance_description"):
        if key in data and data[key] is not None:
            data[key] = str(data[key])
            if len(data[key]) > 2000:
                raise HTTPException(status_code=400, detail=f"{key} too long")

    allowed = {"user_name", "preferred_name", "relationship_type", "sentiment", "appearance_description"}
    updates = {k: v for k, v in data.items() if k in allowed}
    if not updates:
        raise HTTPException(status_code=400, detail="No valid fields to update")

    conn = get_mila_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.cursor()
        exists = cur.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if not exists:
            if not peer_exists(conn, user_id):
                raise HTTPException(status_code=404, detail="Собеседник не найден.")
            cur.execute(
                "INSERT INTO users (user_id, user_name, preferred_name, relationship_type, sentiment, appearance_description) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (user_id,
                 updates.get("user_name"),
                 updates.get("preferred_name"),
                 updates.get("relationship_type", "auto"),
                 updates.get("sentiment", 0.0),
                 updates.get("appearance_description")),
            )
        else:
            set_clause = ", ".join(f"{k} = ?" for k in updates)
            cur.execute(f"UPDATE users SET {set_clause} WHERE user_id = ?",
                        list(updates.values()) + [user_id])

        # Record attitude history when sentiment/relationship changed
        if "sentiment" in updates or "relationship_type" in updates:
            row = cur.execute(
                "SELECT sentiment, relationship_type FROM users WHERE user_id = ?",
                (user_id,)).fetchone()
            cur_s = float(row["sentiment"]) if row and row["sentiment"] is not None else 0.0
            cur_r = (row["relationship_type"] or "auto") if row else "auto"
            last = cur.execute(
                "SELECT sentiment, relationship_type FROM user_attitude_history "
                "WHERE user_id = ? ORDER BY id DESC LIMIT 1", (user_id,)).fetchone()
            if (not last or abs(float(last["sentiment"] or 0.0) - cur_s) > 1e-9
                    or (last["relationship_type"] or "") != cur_r):
                record_attitude(conn, user_id, cur_s, cur_r, "manual")
        conn.commit()
    finally:
        conn.close()

    add_event("user_update", f"User {user_id[:8]}... updated: {', '.join(updates.keys())}")
    return _user_detail(user_id)


@router.get("/api/users/{user_id}/memories", response_model=MemoryListResponse)
async def list_user_memories(
    user_id: str,
    search: Optional[str] = Query(None, description="Search in content"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=200),
):
    """Paginated memories stored about a specific user."""
    conn = get_mila_conn()
    try:
        cur = conn.cursor()
        conds = ["user_id = ?"]
        from core.db import TEST_FACT_ORIGIN, is_test_user_id
        if is_test_user_id(user_id):
            conds.append(TEST_FACT_ORIGIN)
        params: list = [user_id]
        if search:
            conds.append("content LIKE ?")
            params.append(f"%{search}%")
        where = "WHERE " + " AND ".join(conds)
        total = cur.execute(f"SELECT COUNT(*) c FROM private_memories {where}", params).fetchone()["c"]
        offset = (page - 1) * limit
        rows = cur.execute(
            f"SELECT * FROM private_memories {where} ORDER BY time DESC LIMIT ? OFFSET ?",
            params + [limit, offset]).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            items.append(MemoryItem(
                mem_id=d.get("mem_id", ""),
                user_id=str(d.get("user_id", "")),
                content=d.get("content", ""),
                type=d.get("type", "fact"),
                tag=d.get("tag"),
                importance=d.get("importance", 0.5),
                confidence=0.5,
                source_chat_id=d.get("source_chat_id"),
                source_message_id=d.get("source_message_id"),
                created_at=d.get("time"),
                last_accessed_at=d.get("last_accessed_at"),
                faiss_id=d.get("faiss_id"),
                indexed=d.get("faiss_id") is not None,
            ))
    finally:
        conn.close()
    return MemoryListResponse(items=items, total=total, page=page, limit=limit)


@router.post("/api/users/{user_id}/memories", response_model=MemoryItem)
async def create_user_memory(user_id: str, req: UserMemoryCreateRequest):
    """Manually add a memory about a user (goes through the same pipeline as auto-extracted ones)."""
    from core.db import is_test_user_id
    if is_test_user_id(user_id):
        # Test sessions are deliberately not Telegram peers. The shared
        # memory entry point enforces a configured synthetic identity.
        return await create_memory(MemoryCreateRequest(user_id=user_id, **req.model_dump()))
    async with chat_activity(user_id):
        with closing(get_mila_conn()) as conn:
            if not peer_exists(conn, user_id):
                raise HTTPException(status_code=404, detail="Собеседник не найден.")
        return await create_memory(MemoryCreateRequest(user_id=user_id, **req.model_dump()))


@router.get("/api/users/{user_id}/messages", response_model=UserMessageListResponse)
async def list_user_messages(
    user_id: str,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    """Paginated dialog history (chunks) for a specific user, newest first."""
    conn = get_mila_conn()
    try:
        cur = conn.cursor()
        try:
            chat_names = {str(r["chat_id"]): (r["chat_name"] or "") for r in cur.execute("SELECT chat_id, chat_name FROM chats")}
        except Exception:
            chat_names = {}
        try:
            total = cur.execute("SELECT COUNT(*) c FROM private_chunks WHERE user_id = ?", (user_id,)).fetchone()["c"]
        except Exception:
            total = 0
        offset = (page - 1) * limit
        items = _recent_messages(cur, chat_names, user_id, limit=limit, offset=offset)
    finally:
        conn.close()
    return UserMessageListResponse(items=items, total=total, page=page, limit=limit)


@router.get("/api/users/{user_id}/attitude-history", response_model=AttitudeHistoryResponse)
async def get_attitude_history(user_id: str, limit: int = Query(100, ge=1, le=500)):
    """Sentiment/relationship change history for the attitude graph."""
    conn = get_mila_conn()
    try:
        cur = conn.cursor()
        rows = cur.execute(
            "SELECT sentiment, relationship_type, changed_by, created_at "
            "FROM user_attitude_history WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit)).fetchall()
        items = [AttitudePoint(
            sentiment=float(r["sentiment"] or 0.0),
            relationship_type=r["relationship_type"] or "auto",
            changed_by=r["changed_by"] or "manual",
            created_at=r["created_at"],
        ) for r in reversed(rows)]
    finally:
        conn.close()
    return AttitudeHistoryResponse(items=items, total=len(items))


def _portrait_user_detail(user_id: str) -> UserDetailResponse:
    if user_id == "test-user" or user_id.startswith("test-user:"):
        raise HTTPException(status_code=404, detail="Пользователь не найден.")
    return _user_detail(user_id)


def _ensure_portrait_user(conn, user_id: str) -> None:
    # Старые профили иногда существуют только в истории сообщений.
    conn.execute("INSERT INTO users(user_id) VALUES (?) ON CONFLICT(user_id) DO NOTHING", (user_id,))


@router.post("/api/users/{user_id}/portrait", response_model=SavedPortrait)
async def generate_portrait(user_id: str):
    """Generate and immediately save the same portrait used by Mila at runtime."""
    async with chat_activity(user_id):
        return await _generate_portrait(user_id)


async def _generate_portrait(user_id: str):
    from core.sleep.processes import _create_night_llm

    detail = _portrait_user_detail(user_id)
    sleep = get_current_state()
    if sleep["state"] != SleepState.AWAKE:
        raise HTTPException(status_code=409, detail="Портрет можно сгенерировать после завершения сна.")

    own_id = get_bot_user_id() or ""
    with closing(get_mila_conn()) as conn:
        peer = get_portrait_peer(conn, user_id)
        if peer is None:
            peer = {**detail.model_dump(), "items_json": None, "inputs_json": None, "updated_at": None}
        update = prepare_portrait(conn, peer, own_id, now_local().date().isoformat(), force=True)
    if not update or not update.needs_model:
        raise HTTPException(status_code=422, detail="Для генерации пока мало сведений. Портрет можно создать вручную.")

    try:
        client = _create_night_llm()
        try:
            async with asyncio.timeout(45):
                items = await generate_portrait_items(client, update)
        finally:
            await client.client.close()
    except Exception as exc:
        print(f"[Portraits] Manual generation failed ({type(exc).__name__})")
        raise HTTPException(status_code=502, detail="Ночная модель не вернула корректный портрет.") from exc
    if not items:
        raise HTTPException(status_code=422, detail="Модель не нашла сведений для портрета. Можно заполнить его вручную.")

    with closing(get_mila_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not peer_exists(conn, user_id):
            raise HTTPException(status_code=404, detail="Собеседник не найден.")
        version = conn.execute("SELECT version FROM sleep_state WHERE id=1").fetchone()["version"]
        if version != sleep["version"]:
            raise HTTPException(status_code=409, detail="Состояние сна изменилось. Повторите генерацию после пробуждения.")
        _ensure_portrait_user(conn, user_id)
        if not apply_portrait(conn, user_id, update.payload(items)):
            raise HTTPException(status_code=409, detail="Портрет уже изменился. Обновите страницу и повторите генерацию.")
        saved = get_portrait(conn, user_id)
        if saved is None:
            raise HTTPException(status_code=422, detail="Сгенерированные сведения уже потеряли актуальность.")

    add_event("portrait", "Портрет сгенерирован и сохранён")
    return saved


@router.put("/api/users/{user_id}/portrait", response_model=SavedPortrait)
async def edit_portrait(user_id: str, request: PortraitUpdateRequest):
    """Create or edit the saved portrait without a model call."""
    _portrait_user_detail(user_id)
    with closing(get_mila_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not peer_exists(conn, user_id):
            raise HTTPException(status_code=404, detail="Собеседник не найден.")
        saved = get_portrait(conn, user_id)
        if (saved["revision"] if saved else None) != request.revision:
            raise HTTPException(status_code=409, detail="Портрет уже изменился. Обновите страницу перед сохранением.")
        peer = get_portrait_peer(conn, user_id)
        previous = json.loads(peer["items_json"] or "[]") if peer else []
        by_text = {item["text"]: item for item in previous}
        texts = dict.fromkeys(" ".join(text.split()) for text in request.items)
        items = [
            by_text.get(text, {"text": text, "facts": {}, "expires_on": None, "manual": True})
            for text in texts
        ]
        _ensure_portrait_user(conn, user_id)
        apply_portrait(conn, user_id, {
            "items": items,
            "inputs": json.loads(peer["inputs_json"] or "{}") if peer else {},
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })
        result = get_portrait(conn, user_id)
        if result is None:
            raise HTTPException(status_code=422, detail="Добавьте хотя бы один актуальный пункт.")

    add_event("portrait", "Портрет отредактирован вручную")
    return result
