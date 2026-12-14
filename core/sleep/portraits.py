"""Refresh durable portraits after the night's facts and dialogue summaries."""

import asyncio
import json
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timezone

from core.db import get_bot_user_id, get_conn
from core.llm.persona import load_prompt
from core.local_time import local_iso, now_local
from core.memory.portraits import MAX_ITEMS, MAX_ITEM_LENGTH, active_items, fact_digest
from core.relationships import MEANINGFUL_CHUNK, incoming_count, relationship_tier
from core.sleep.state import get_current_state, stage_operation

FACT_LIMIT = 24
MESSAGE_LIMIT = 10
_PEER_SELECT = """
    SELECT u.user_id, u.sentiment, u.relationship_type, p.items_json, p.inputs_json, p.updated_at,
           coalesce(nullif(u.preferred_name,''), nullif(u.user_name,''), u.user_id) AS display_name
    FROM users u LEFT JOIN user_portraits p ON p.user_id=u.user_id
"""


@dataclass
class PortraitUpdate:
    context: dict
    references: dict
    inputs: dict
    previous: list[dict]
    items: list[dict]
    updated_at: str | None
    needs_model: bool

    def payload(self, items: list[dict]) -> dict:
        """Include the source revision so a late update cannot overwrite a newer edit."""
        return {
            "items": items, "inputs": self.inputs, "expected_updated_at": self.updated_at,
            "updated_at": (self.updated_at if items == self.previous and self.updated_at
                           else datetime.now(timezone.utc).isoformat()),
        }


def get_portrait_peer(conn, user_id: str):
    """Read the profile and saved portrait inputs for one known user."""
    return conn.execute(_PEER_SELECT + " WHERE u.user_id=?", (user_id,)).fetchone()


def prepare_portrait(conn, peer, own_id: str, today: str, *, force: bool = False) -> PortraitUpdate | None:
    """Build the model inputs. On explicit refresh, revisit existing evidence as well."""
    user_id = peer["user_id"]
    inputs = json.loads(peer["inputs_json"] or "{}")
    previous = json.loads(peer["items_json"] or "[]")
    valid = active_items(conn, previous, user_id, today)
    facts = conn.execute(
        """SELECT mem_id, content, time FROM private_memories WHERE user_id=? AND (type='fact' OR type IS NULL)
           AND trim(content)!='' ORDER BY """ +
        ("rowid DESC" if inputs and not force else "importance DESC, rowid DESC"), (user_id,),
    ).fetchall()
    current = {fact["mem_id"]: fact_digest(fact["content"]) for fact in facts}
    seen = inputs.get("facts", {})
    changed = [fact["mem_id"] for fact in facts if current[fact["mem_id"]] != seen.get(fact["mem_id"])]
    selected = set(changed[:FACT_LIMIT])
    if force and len(selected) < FACT_LIMIT:
        seen_ids = [fact["mem_id"] for fact in facts if fact["mem_id"] not in selected]
        selected.update(seen_ids[:FACT_LIMIT - len(selected)])
    prior_sources = {key for item in valid for key in item["facts"]}
    sources = [fact for fact in facts if fact["mem_id"] in selected | prior_sources]
    numbers = {fact["mem_id"]: number for number, fact in enumerate(sources, 1)}
    summary = conn.execute(
        """SELECT id, summary_text FROM sleep_dialog_summary_log
           WHERE chat_id=? AND rolled_back=0 AND id>? AND trim(summary_text)!=''
           ORDER BY id DESC LIMIT 1""",
        (user_id, 0 if force else inputs.get("summary_id", 0)),
    ).fetchone()
    last_message = inputs.get("message_row", 0)
    messages = conn.execute(
        f"""SELECT rowid, user_id, time_start, substr(content,1,500) AS text FROM private_chunks
            WHERE chat_id=? AND user_id IN (?, ?) AND rowid>? AND {MEANINGFUL_CHUNK}
            ORDER BY rowid DESC LIMIT ?""",
        (user_id, user_id, own_id, 0 if force else last_message, MESSAGE_LIMIT),
    ).fetchall()
    sentiment = peer["sentiment"] or 0
    relation_type = peer["relationship_type"] or "auto"
    relation = {
        "близость": relationship_tier(sentiment, relation_type, incoming_count(conn, user_id)).label,
        "тип связи": relation_type,
        "оценка": round(sentiment, 2),
    }
    next_inputs = {
        "facts": {key: digest for key, digest in current.items()
                  if key in selected or seen.get(key) == digest},
        "summary_id": max(summary["id"], inputs.get("summary_id", 0)) if summary else inputs.get("summary_id", 0),
        "message_row": max(last_message, messages[0]["rowid"]) if messages else last_message,
        "relationship": relation,
    }
    if not force and inputs == next_inputs and valid == previous:
        return None
    needs_model = bool(selected or summary or messages or (valid and (force or relation != inputs.get("relationship"))))
    context = {
        "сегодня": today,
        "собеседник": peer["display_name"],
        "отношение": relation,
        "прошлый портрет": [
            {"text": item["text"], "expires_on": item["expires_on"],
             "fact_ids": [numbers[key] for key in item["facts"]],
             "введён вручную": item.get("manual", False)}
            for item in valid
        ],
        "факты": [
            {"id": number, "новый": current[fact["mem_id"]] != seen.get(fact["mem_id"]),
             "записан": local_iso(fact["time"]) if fact["time"] else None,
             "текст": fact["content"][:500]}
            for number, fact in enumerate(sources, 1)
        ],
        "сводка": summary["summary_text"][:1600] if summary else None,
        "последние реплики": [
            {"автор": "Мила" if row["user_id"] == own_id else "Собеседник",
             "время": local_iso(row["time_start"]) if row["time_start"] else None,
             "текст": row["text"]}
            for row in reversed(messages[:4] if summary else messages)
        ],
    }
    references = {number: (key, current[key]) for key, number in numbers.items()}
    return PortraitUpdate(context, references, next_inputs, previous, valid, peer["updated_at"], needs_model)


def _parse_items(response: dict, references: dict) -> list[dict]:
    raw = response["thoughts"].strip()
    start = raw.find("{")
    if start < 0:
        raise ValueError("Missing portrait JSON")
    # Some providers wrap the answer in a Markdown block or add a preamble.
    document, _ = json.JSONDecoder().raw_decode(raw, start)
    items = document["items"]
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        raise ValueError("Invalid portrait items")
    result = []
    for item in items:
        body = " ".join(item["text"].split())
        if not body or len(body) > MAX_ITEM_LENGTH:
            raise ValueError("Invalid portrait item length")
        fact_ids = item["fact_ids"]
        if not isinstance(fact_ids, list) or any(type(number) is not int for number in fact_ids):
            raise ValueError("Invalid portrait sources")
        expiry = item["expires_on"]
        if expiry is not None:
            expiry = date.fromisoformat(expiry).isoformat()
        result.append({"text": body, "facts": dict(references[number] for number in fact_ids),
                       "expires_on": expiry})
    return result


async def generate_portrait_items(client, update: PortraitUpdate) -> list[dict]:
    """Generate validated items, with one correction request for malformed output."""
    prompt = load_prompt("portrait/update")
    messages = [{"role": "user", "content": json.dumps(update.context, ensure_ascii=False)}]
    previous = {item["text"]: item for item in update.items}
    for attempt in range(2):
        response = await client.generate(
            messages=messages, system_prompt=prompt, max_tokens=1600 if attempt == 0 else 2400, max_retries=1,
        )
        try:
            items = _parse_items(response, update.references)
        except (ValueError, KeyError, TypeError, AttributeError):
            if attempt:
                raise
            print("[Portraits] Invalid output format; retrying")
            messages.append({"role": "user", "content": "Повтори ответ одним полным объектом JSON по схеме. "
                             "Укажи только номера фактов из входных данных."})
            continue
        for item in items:
            existing = previous.get(item["text"])
            if existing:
                item["facts"].update(existing["facts"])
                if existing.get("manual"):
                    item["manual"] = True
        return items


async def process_portraits(session_id: str, create_llm) -> tuple[bool, str]:
    """Stage new profiles; failed requests remain eligible on a later night."""
    own_id = get_bot_user_id()
    if not own_id:
        return True, "Telegram account identity unavailable"
    today = now_local().date().isoformat()
    with closing(get_conn()) as conn:
        peers = conn.execute(
            _PEER_SELECT + f"""
                JOIN (SELECT user_id, max(julianday(time_start)) AS last_at
                      FROM private_chunks WHERE chat_id=user_id AND {MEANINGFUL_CHUNK}
                      GROUP BY user_id) activity ON activity.user_id=u.user_id
                WHERE u.user_id!=? AND u.user_id!='test-user' AND u.user_id NOT GLOB 'test-user:*'
                ORDER BY activity.last_at DESC, u.user_id""", (own_id,),
        ).fetchall()

    staged = empty = failures = 0
    client = None
    deadline = get_current_state().get("scheduled_end_at")
    budget = 60.0
    if deadline:
        end = datetime.fromisoformat(deadline)
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        budget = max(0, min(budget, (end - datetime.now(timezone.utc)).total_seconds()))
    if not budget:
        return True, "No time left for portraits before wake"

    try:
        async with asyncio.timeout(budget):
            for peer in peers:
                with closing(get_conn()) as conn:
                    update = prepare_portrait(conn, peer, own_id, today)
                if update is None:
                    continue
                items = update.items
                if update.needs_model:
                    try:
                        if client is None:
                            client = create_llm()
                        async with asyncio.timeout(25):
                            items = await generate_portrait_items(client, update)
                    except Exception as exc:
                        print(f"[Portraits] Portrait generation deferred ({type(exc).__name__})")
                        failures += 1
                        continue
                stage_operation(session_id, "upsert", "user_portraits", peer["user_id"], update.payload(items))
                staged += 1
                if not items:
                    empty += 1
    except TimeoutError:
        return False, f"Staged {staged} portraits before timeout ({empty} empty), {failures} failed"
    finally:
        if client is not None:
            await client.client.close()
    return failures == 0, f"Staged {staged} portraits ({empty} empty), {failures} deferred"
