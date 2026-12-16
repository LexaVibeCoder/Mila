"""Read-only inspection of a selected topic through the live disclosure filter."""
from __future__ import annotations

import json
import time
from contextlib import closing

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from core import db
from core.events import ConversationKey
from core.groups import audience, community, context, inbox, plans, summaries
from core.groups.policy import policy_for
from core.groups.tokens import shorten

router = APIRouter()


def _assessment(conn, key):
    row = conn.execute("SELECT * FROM group_assessment WHERE chat_id=?", (key.chat_id,)).fetchone()
    if not row:
        return None
    stale = (not row["last_support"] or time.time()-row["last_support"] >= community.STALE
             or community.changed(conn, row))
    return {
        "evaluated": row["evaluated"], "night": row["night"], "proposal": row["proposal"],
        "streak": row["streak"], "reason": row["reason"], "stale": stale,
        "metrics": json.loads(row["metrics"]), "norm": json.loads(row["norms"]).get(key.topic_id),
        "evidence": json.loads(row["evidence"]), "contradictions": json.loads(row["contradictions"]),
    }


def _sources(conn, target, kind, item_id):
    rows = []
    if not audience.allowed(conn, target, kind, item_id, evidence=rows):
        return []
    result = []
    key = target.policy.key
    for row in rows:
        if (row["chat_id"], row["topic_id"]) != key.ids:
            # A transferable statement does not transfer another room's transcript.
            continue
        source = audience.source(conn, key, row["message_id"], row["source_version"])
        text = None
        if source and audience.allowed(conn, target, "message", source["chunk_id"]):
            text = shorten(source["content"], 240)
        result.append({
            "message": row["message_id"], "version": row["source_version"], "scope": row["scope"],
            "valid_until": row["valid_until"], "retained": bool(row["retained"]),
            "at": source["sent"] if source else None, "text": text,
        })
    return result


def _card(conn, target, peer):
    if not peer or not audience.member(conn, target.policy.key.chat_id, peer):
        return None
    card = audience.card(conn, target, peer)
    items = []
    for kind in ("fact", "portrait", "plan", "hint"):
        for item in audience.visible(conn, target, kind, peer, limit=20):
            sources = _sources(conn, target, kind, item["id"])
            if kind == "fact":
                version, manual = conn.execute(
                    "SELECT revision,manually_edited FROM memories WHERE mem_id=?", (item["id"],)).fetchone()
            else:
                version, manual = conn.execute(
                    "SELECT version,manual FROM group_items WHERE id=?", (item["id"],)).fetchone()
            items.append({**item, "kind": kind, "sources": sources, "version": version, "manual": bool(manual)})
    return {"id": peer, "tone": card.get("tone", "unknown"), "items": items}


def _episodes(conn, target, offset):
    key = target.policy.key
    result = []
    for row in conn.execute("""
        SELECT * FROM group_episodes WHERE chat_id=? AND topic_id=? AND status='published'
        ORDER BY ended DESC,id LIMIT 11 OFFSET ?
    """, (*key.ids, offset)):
        items = []
        for item_id, body in conn.execute("""
            SELECT id,body FROM group_items WHERE episode_id=? AND kind='summary'
            AND version=? AND status='current' ORDER BY rowid
        """, (row["id"], row["version"])):
            if not audience.allowed(conn, target, "summary", item_id):
                continue
            finding = summaries.Finding.model_validate_json(body)
            items.append({"kind": finding.kind, "text": finding.text, "date": finding.date,
                          "sources": _sources(conn, target, "summary", item_id)})
        result.append({
            "id": row["id"], "version": row["version"], "started": row["started"], "ended": row["ended"],
            "gap": bool(row["gap"]), "items": items, "previous": row["previous_id"],
        })
    return result[:10], len(result) > 10


def _preview(conn, policy):
    # The operator never trigger-fetches parents, media or messages, nor marks them read.
    recent = [event for event in reversed(inbox.timeline(conn, policy.key))
              if audience.permits_original(conn, policy, event)]
    return context.memory_header(conn, policy, recent[:12], [])


@router.get("/{chat}/memory")
def inspect_memory(chat: str, response: Response, topic: str = Query(pattern=r"^[0-9]{1,10}$"),
                   member_offset: int = Query(0, ge=0, le=10**7), episode_offset: int = Query(0, ge=0, le=10**7),
                   peer: str | None = None):
    """Return operator metadata and a separately rendered view of the last twelve speakers' lines."""
    response.headers["Cache-Control"] = "no-store"
    key = ConversationKey(chat, topic)
    with closing(db.get_conn()) as conn:
        conn.execute("BEGIN")
        if not conn.execute("SELECT 1 FROM group_access WHERE chat_id=?", (chat,)).fetchone():
            raise HTTPException(404, "Группа не найдена.")
        profile = conn.execute("SELECT * FROM group_profiles WHERE chat_id=?", (chat,)).fetchone()
        known = conn.execute("SELECT count(*) FROM chat_members WHERE chat_id=? AND member_status='member'",
                             (chat,)).fetchone()[0]
        rows = conn.execute("""
            SELECT user_id,public_name,member_kind,role,observed_via,last_seen FROM chat_members
            WHERE chat_id=? AND member_status='member'
            ORDER BY member_kind='user' DESC,last_seen DESC,user_id LIMIT 25 OFFSET ?
        """, (chat, member_offset)).fetchall()
        data = {
            "topic": topic, "classification": profile["group_class"] if profile else "unknown",
            "assessment": _assessment(conn, key),
            "roster": {
                "known": known, "expected": (profile["member_count"] or None) if profile else None,
                "complete": bool(profile and profile["roster_complete"]),
                "members": [dict(r) for r in rows],
            },
            "card": None, "episodes": [], "more_episodes": False, "agreements": [], "preview": None,
        }
        policy = policy_for(key, conn=conn)
        if not policy or not policy.active or not conn.execute(
                "SELECT 1 FROM group_topics WHERE chat_id=? AND topic_id=?", key.ids).fetchone():
            return data
        target = audience.Audience(policy)
        data["card"] = _card(conn, target, peer if peer is not None else (rows[0]["user_id"] if rows else None))
        data["episodes"], data["more_episodes"] = _episodes(conn, target, episode_offset)
        data["agreements"] = [
            {"id": r["item_id"], "kind": r["kind"], "body": r["body"], "due": r["due"],
             "owner": "Мила" if r["own"] else r["public_name"],
             "sources": _sources(conn, target, r["kind"], r["item_id"])}
            for r in plans.current(conn, policy, limit=40)
        ]
        data["preview"] = _preview(conn, policy)
        if not target.current(conn):
            raise HTTPException(409, "Доступ к группе изменился.")
        return data


class Correction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=1, lt=2**63)
    text: str = Field(min_length=1, max_length=260)


@router.put("/{chat}/topics/{topic}/facts/{mid}")
def correct_fact(chat: str, topic: str, mid: str, edit: Correction):
    """A correction stays inside one authorized topic, even for previously shared facts."""
    from core.groups.corrections import correct
    try:
        new_id, version = correct(ConversationKey(chat, topic), mid, edit.expected_version, edit.text)
    except ValueError:
        raise HTTPException(409, "Проверьте текст правки, версию факта и доступ к теме.") from None
    return {"id": new_id, "version": version}


@router.delete("/{chat}/memory")
def clear(chat: str):
    """Clear all local topics of exactly one group and retry deferred cleanup."""
    from core.chat_deletion import ChatCleanupError, ChatDeletionConflict, clear_group
    try:
        if not clear_group(chat):
            raise HTTPException(404, "Группа не найдена.")
    except ChatDeletionConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except ChatCleanupError:
        raise HTTPException(503, "Очистка файлов прервалась. Повторите очистку группы.") from None
    return {"success": True}
