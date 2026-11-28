"""Semantic deduplication during extraction and review of stored facts."""

import json
from collections import defaultdict
from contextlib import closing

import httpx

from core.db import get_conn, get_fact_rows
from core.llm.alerts import report_llm_failure
from core.llm.decision import decide_choice, decision_model_config
from core.llm.persona import load_prompt
from core.local_time import now_local
from core.memory.indexer import get_indexer
from Mila_observatory.runtime import runtime_config

_BATCH_CHARS = 8_000
_BATCH_SIZE = 16
_OVERLAP_CRITERIA = {
    "duplicate": "Все сведения уже присутствуют в опорных фактах.",
    "new": "Ни одно из сведений не повторяется по смыслу.",
    "partial": "Часть сведений уже известна, часть добавляет новую информацию.",
}

_REVIEW_TOOL = {
    "type": "function",
    "function": {
        "name": "submit_fact_review",
        "description": "Return deletions and shortened versions of editable facts.",
        "parameters": {
            "type": "object",
            "properties": {
                "changes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "content": {"type": ["string", "null"]},
                        },
                        "required": ["id", "content"],
                    },
                },
            },
            "required": ["changes"],
        },
    },
}


def _batches(facts):
    batch = []
    size = 0
    for fact in facts:
        length = len(fact["content"] or "")
        if batch and (len(batch) >= _BATCH_SIZE or size + length > _BATCH_CHARS):
            yield batch
            batch = []
            size = 0
        batch.append(fact)
        size += length
    if batch:
        yield batch


def _parse_changes(response, editable) -> dict[str, str | None]:
    calls = response.get("tool_calls") or []
    if len(calls) != 1 or calls[0].function.name != "submit_fact_review":
        raise ValueError("Missing fact review tool call")
    args = json.loads(calls[0].function.arguments)
    if not isinstance(args, dict) or not isinstance(args.get("changes"), list):
        raise ValueError("Invalid fact review result")
    changes = {}
    for change in args["changes"]:
        if not isinstance(change, dict) or not isinstance(change.get("id"), str):
            raise ValueError("Invalid fact review ID")
        fact_id = change["id"]
        if fact_id not in editable or fact_id in changes or "content" not in change:
            raise ValueError("Unexpected fact review ID or missing content")
        content = change["content"]
        if content is not None:
            original = editable[fact_id].strip()
            if not isinstance(content, str) or not 0 < len(content.strip()) < len(original):
                raise ValueError("Edited fact must be shorter and non-empty")
            content = content.strip()
        changes[fact_id] = content
    return changes


async def _review_batch(verifier, facts, references=(), *, compare_only=False):
    # Use request-local IDs. The model never sees user IDs or controls SQLite IDs.
    editable = {str(i): fact["content"] or "" for i, fact in enumerate(facts, 1)}
    payload = {
        "режим": "сравнение" if compare_only else "ревизия",
        "сегодня": now_local().date().isoformat(),
        "редактируемые факты": [
            {"id": str(i), "text": fact["content"], "saved_at": fact.get("time"),
             "importance": fact.get("importance")}
            for i, fact in enumerate(facts, 1)
        ],
        "опорные факты": [fact["content"] for fact in references],
    }
    messages = [{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]
    for attempt in range(2):
        response = await verifier.generate(
            messages=messages,
            system_prompt=load_prompt("memory/fact_review"),
            tools=[_REVIEW_TOOL],
            tool_choice=runtime_config.get("night_llm.tool_choice", "required") or "required",
            max_tokens=4096,
        )
        try:
            changes = _parse_changes(response, editable)
            return {facts[int(i) - 1]["mem_id"]: content for i, content in changes.items()}
        except (ValueError, TypeError, AttributeError):
            if attempt == 1:
                raise
            messages.append({
                "role": "user",
                "content": "Повтори вызов. Используй только ID редактируемых фактов. "
                           "Сокращённый текст должен быть короче оригинала и непустым.",
            })


async def deduplicate_new_fact(user_id: str, content: str, make_verifier) -> str | None:
    """Keep the new information, or return None when the entire fact is known."""
    config = decision_model_config()
    if config is None:
        return content
    with closing(get_conn()) as conn:
        known = [fact for fact in get_fact_rows(conn, user_id) if (fact["content"] or "").strip()]
    if not known:
        return content

    partial = []
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            for batch in _batches(known):
                choice = await decide_choice(
                    client, config, {"candidate": content, "known": [fact["content"] for fact in batch]},
                    "fact_overlap", load_prompt("memory/fact_overlap"), _OVERLAP_CRITERIA,
                )
                if choice == "duplicate":
                    return None
                if choice == "partial":
                    partial.append(batch)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
        await report_llm_failure("Ночная проверка повторов в фактах", exc)
        return content
    if not partial:
        return content

    try:
        verifier = make_verifier()
        remaining = content
        for batch in partial:
            changes = await _review_batch(
                verifier, [{"mem_id": "candidate", "content": remaining}], batch, compare_only=True,
            )
            remaining = changes.get("candidate", remaining)
            if remaining is None:
                return None
        return remaining
    except Exception as exc:
        await report_llm_failure("Ночная проверка частичного повторения факта", exc)
        return content


async def review_stored_facts(verifier) -> dict[str, int]:
    """Plan the whole review, then atomically apply edits to unchanged groups."""
    snapshot = defaultdict(list)
    with closing(get_conn()) as conn:
        for fact in get_fact_rows(conn):
            snapshot[fact["user_id"]].append(fact)

    changes = {}
    for user_id, facts in snapshot.items():
        retained_batches = []
        edited = {}
        for batch in _batches(facts):
            edited.update(await _review_batch(verifier, batch))
            current = _remaining(batch, edited)
            # Earlier batches have already passed the one-week test. Use each
            # as a reference so distant duplicates can be found in bounded requests.
            for reference in retained_batches:
                if not current:
                    break
                edited.update(await _review_batch(verifier, current, reference, compare_only=True))
                current = _remaining(current, edited)
            if current:
                retained_batches.append(current)
        if edited:
            changes[user_id] = edited

    result = await get_indexer().apply_fact_review(snapshot, changes) if changes else {
        "removed": 0, "shortened": 0, "skipped": 0, "pending_index": 0,
    }
    return {"reviewed": sum(map(len, snapshot.values())), **result}


def _remaining(facts, changes):
    kept = []
    for fact in facts:
        content = changes.get(fact["mem_id"], fact["content"])
        if content is not None or fact["mem_id"] not in changes:
            kept.append({**fact, "content": content})
    return kept
