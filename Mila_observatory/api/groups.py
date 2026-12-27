"""Operator controls. No route accepts model credentials or invokes Telegram."""
from __future__ import annotations

import time
from contextlib import closing

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from config import settings
from core import db
from core.chat_deletion import disable_group
from core.events import ConversationKey
from core.groups import audit, community, focus
from core.groups.policy import (GroupDefaults, GroupOptions, configure_group, group_defaults,
                                participation_options, policy_for, read_options, remove_group, restore_group, resume_topic)
from Mila_observatory import runtime
from Mila_observatory.api.group_memory import router as memory_router

router = APIRouter(prefix="/api/groups", tags=["groups"])
router.include_router(memory_router)


class DefaultsEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: str
    options: GroupDefaults


class Version(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=0)


class GroupEdit(Version):
    options: GroupOptions


def _providers(defaults):
    cfg = runtime.runtime_config
    return {
        "liquid": {"models": [defaults.decision_model],
                   "data": "Текст события, короткая история, закладки и степень знакомства."},
        "main": {"models": [cfg.get("llm.model") or settings.MAIN_LLM_MODEL],
                 "data": "Уведомления, беседа, разрешённые карточки, результаты поиска и дневные сводки."},
        "night": {"models": list(filter(None, [cfg.get("night_llm.model") or settings.MAIN_LLM_MODEL,
                                               cfg.get_model_section("decision_llm").get("model")])),
                  "data": "Прочитанные эпизоды, факты, оценки группы и прямые обмены для оценки отношений."},
        "embeddings": {"models": [settings.EMBED_MODEL],
                       "data": "Поисковый запрос и разрешённые фрагменты памяти для индекса."},
        "reranker": {"models": ["BGE · локально"],
                     "data": "Поисковый запрос и разрешённые кандидаты для сортировки."},
        "media": {"models": sorted({a.model for a in cfg.get_media_analyzers() if a.kinds and a.provider == "api"}),
                  "data": "Вложения из разрешённой беседы для описания содержимого."},
    }


def _topic(conn, key, name, now):
    policy = policy_for(key, conn=conn, now=now)
    boundary = conn.execute("SELECT changed FROM group_boundaries WHERE chat_id=? AND topic_id=?",
                            key.ids).fetchone()
    queued = waiting = running = 0
    if policy and not policy.muted:
        if policy.active:
            queued = conn.execute("""
                SELECT count(*) FROM group_notices WHERE chat_id=? AND topic_id=? AND policy_version=?
                AND expires>? AND shown IS NULL AND recovering=0
            """, (*key.ids, policy.version, now)).fetchone()[0]
        depth = conn.execute("""
            SELECT * FROM group_queue_depth WHERE chat_id=? AND topic_id=? AND policy_version=? AND sampled>?
        """, (*key.ids, policy.version, now-6)).fetchone()
        if depth:
            waiting, running = depth["waiting"], depth["running"]
            queued += depth["simulated"]
    return {
        "id": key.topic_id, "name": name, "mode": policy.mode if policy else "off",
        "muted": bool(policy and policy.muted), "boundary": boundary[0] if boundary else None,
        "providers": sorted(p for p in policy.providers if policy.permits(p)) if policy else [],
        "initiative": community.effective(conn, policy, now=now)[1] if policy else False,
        "notifications": queued, "waiting": waiting, "running": running,
    }


def _group(conn, row, visit, now):
    chat = row["chat_id"]
    options = read_options(row)
    known = dict(conn.execute("SELECT topic_id,name FROM group_topics WHERE chat_id=?", (chat,)))
    topics = [_topic(conn, ConversationKey(chat, tid), known.get(tid, ""), now)
              for tid in sorted(set(known) | set(options.topics), key=int)]
    previous = conn.execute("SELECT topic_id,ended,exit_reason FROM group_visits WHERE chat_id=? "
                            "AND ended IS NOT NULL ORDER BY ended DESC LIMIT 1", (chat,)).fetchone()
    last_contact = conn.execute("SELECT max(contact) FROM current_exchanges WHERE chat_id=?", (chat,)).fetchone()[0]
    active = visit if visit and visit.key.chat_id == chat else None
    return {
        "id": chat, "name": row["chat_name"], "kind": row["chat_kind"],
        "version": row["version"], "options": options, "topics": topics,
        "focus": active.key.topic_id if active else None,
        "last_contact": active.last_contact if active and active.last_contact else last_contact,
        "last_exit": dict(previous) if previous else None,
    }


@router.get("")
def list_groups():
    """Expose the actual intersection of permissions without provider URLs or secrets."""
    defaults, version = group_defaults()
    now = time.time()
    with closing(db.get_conn()) as conn:
        conn.execute("BEGIN")
        visit = focus.active(conn)
        rows = conn.execute("""
            SELECT a.*, c.chat_name, c.chat_kind FROM group_access a
            LEFT JOIN chats c USING(chat_id) WHERE (c.chat_kind IS NULL OR c.chat_kind!='private')
            AND a.removed_at IS NULL ORDER BY a.chat_id
        """).fetchall()
        groups = [_group(conn, row, visit, now) for row in rows]
        removed = [dict(row) for row in conn.execute("""
            SELECT a.chat_id AS id,c.chat_name AS name,a.version,a.removed_mode AS mode
            FROM group_access a LEFT JOIN chats c USING(chat_id)
            WHERE (c.chat_kind IS NULL OR c.chat_kind!='private') AND a.removed_at IS NOT NULL
            ORDER BY a.removed_at DESC,a.chat_id
        """)]
    return {"defaults": defaults, "version": version, "template": participation_options(),
            "providers": _providers(defaults), "groups": groups, "removed_groups": removed}


@router.put("/defaults")
def change_defaults(edit: DefaultsEdit):
    """Invalidate visits and outstanding grants on a global configuration change."""
    try:
        with closing(db.get_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            old, before = group_defaults()
            version = runtime.runtime_config.set_group_defaults(
                edit.options.model_dump(), expected_version=edit.expected_version)
            scope = () if old.external and not edit.options.external else None
            for chat, local in conn.execute("SELECT chat_id,version FROM group_access").fetchall():
                keep = (f"{before}:{local}", f"{version}:{local}")
                focus.revoke(conn, chat, "disabled" if edit.options.mode == "off" else "policy_changed",
                             journal_versions=keep, readable_topics=scope)
        return {"version": version}
    except ValueError:
        raise HTTPException(409, "Настройки уже изменились. Обновите список.") from None
    except OSError:
        raise HTTPException(503, "Конфигурация групп недоступна.") from None


@router.put("/{chat}")
def change_group(chat: str, edit: GroupEdit):
    """Preauthorize a chat ID, without requesting its title or participants."""
    try:
        return {"version": configure_group(chat, edit.options, expected_version=edit.expected_version)}
    except ValueError as exc:
        if str(exc) == "Invalid chat ID":
            raise HTTPException(422, "Проверьте ID группы.") from None
        raise HTTPException(409, "Проверьте версию настроек, тип чата и состояние очистки.") from None


@router.delete("/{chat}")
def delete_group(chat: str, expected_version: int = Query(ge=0)):
    """Remove only from the participation registry, never Telegram or history."""
    try:
        return {"version": remove_group(chat, expected_version)}
    except KeyError:
        raise HTTPException(404, "Группа не найдена.") from None
    except ValueError:
        raise HTTPException(409, "Настройки группы изменились. Обновите список.") from None


@router.post("/{chat}/restore")
def undelete_group(chat: str, edit: Version):
    """An explicit manual return; stale add/edit requests cannot undo removal."""
    try:
        return {"version": restore_group(chat, edit.expected_version)}
    except KeyError:
        raise HTTPException(404, "Удалённая группа не найдена.") from None
    except (ValueError, TypeError):
        raise HTTPException(409, "Настройки группы изменились или идёт очистка. Обновите список.") from None


@router.post("/{chat}/stop")
def stop_group(chat: str):
    """An emergency stop never waits for the operator to refresh a stale form."""
    if not disable_group(chat):
        raise HTTPException(404, "Группа не найдена.")
    return {"mode": "off"}


@router.post("/{chat}/topics/{topic}/resume")
def release_boundary(chat: str, topic: str, edit: Version):
    """A topic stop cannot disappear as a side effect of changing other settings."""
    try:
        return {"version": resume_topic(ConversationKey(chat, topic), edit.expected_version)}
    except ValueError:
        raise HTTPException(409, "Ограничение или настройки изменились. Обновите список.") from None


def _access(conn, chat):
    row = conn.execute("SELECT * FROM group_access WHERE chat_id=?", (chat,)).fetchone()
    if not row:
        raise HTTPException(404, "Группа не найдена.")
    return read_options(row)


@router.get("/{chat}/decisions")
def decisions(chat: str, hours: int = Query(24, ge=1, le=2160),
              topic: str | None = None, before: int | None = Query(None, ge=1, lt=2**63),
              limit: int = Query(50, ge=1, le=100)):
    """Do not include text, message IDs, tools, profiles or hidden reasoning."""
    with closing(db.get_conn()) as conn:
        days = _access(conn, chat).diagnostic_days
        since = time.time() - min(hours, days*24)*3600
        rows = audit.history(conn, chat, since=since, topic=topic, before=before, limit=limit+1)
    return {"since": since, "items": rows[:limit], "next": rows[limit-1]["last"] if len(rows) > limit else None}


@router.get("/{chat}/metrics")
def load_metrics(chat: str, hours: int = Query(24, ge=1, le=2160), mode: str | None = Query(None, pattern="^(active|shadow)$")):
    """Only historical counts are mode-specific. Both modes share the same daily budget."""
    from core.groups import metrics
    with closing(db.get_conn()) as conn:
        conn.execute("BEGIN")
        options = _access(conn, chat)
        data = metrics.report(conn, chat, options, hours, mode=mode)
        topics = [_topic(conn, ConversationKey(chat, tid), "", data["until"]) for tid in options.topics]
        data["queue"] = {field: sum(row[field] for row in topics)
                         for field in ("notifications", "waiting", "running")}
    return data
