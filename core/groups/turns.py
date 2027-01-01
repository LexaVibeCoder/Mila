"""Group details in the existing Pipeline format, scoped to a single turn."""

from __future__ import annotations

import json
import logging
import re
import time
from contextlib import closing

from core import db
from core.events import ConversationKey
from core.groups import audience, audit, inbox, models
from core.groups.policy import policy_for
from core.groups.tokens import encoded
from core.pipeline_logs import PIPELINE_LOG_LIMIT

log = logging.getLogger(__name__)

# A group alias is a short-lived target, not a public identifier. Redact obvious
# pasted credentials too, without reading any secrets from the environment.
_SECRET = re.compile(
    r"(?i)\b(?:group_[a-f0-9]{12}|sk-[a-z0-9_-]{10,}|(?:bearer|basic)\s+[a-z0-9._~+/-]+=*|"
    r"(?:api[_-]?key|access[_-]?token|refresh[_-]?token|password|authorization)"
    r"[\s\\\"']*[:=][\s\\\"']*(?:(?:bearer|basic)\s+)?[^\s\\\"',}]+)"
)


async def complete(policy, attempts, messages, tools, usage, *, activity_base=None, activity_grants=(), **options):
    """Observe only a permitted main call, never a private or auxiliary request."""
    if not (policy.active and policy.permits("main")):
        return await models.complete(messages, tools, usage, **options)
    if activity_grants:
        from contextlib import closing
        from core import db
        from core.groups import audience
        from core.groups.budget import CallDenied
        with closing(db.get_conn()) as conn:
            if not all(audience.allowed(conn,audience.Audience(policy),kind,item)
                       for kind,item in activity_grants):
                raise CallDenied("cancelled")
    from core.llm.turn_memory import refresh_group_activity
    messages=refresh_group_activity(messages,activity_base,policy=policy,grants=activity_grants)
    item = {}
    token = audit._current_request.set(item)
    started = time.monotonic()
    try:
        # Even a locally rejected attempt may have a prepared prompt. The model
        # adapter records any prompt changes, not credentials or transport data.
        audit.request(messages, tools, model=None)
        result = await models.complete(messages, tools, usage, **options)
        try:
            from core.tools.executor import single_action
            choice, args = single_action(result, tools)
            if choice == "enter_dialog":
                args.pop("note", None)
            item["response"] = {
                "thoughts": args.get("text", "") if choice == "plain_text" else "",
                "tool_calls": [{"name": choice, "arguments": encoded(args)}] if choice in item["tools"] else [],
            }
            if choice != 'plain_text' and isinstance(result.get('content'),str) and result['content'].strip():
                # Generated text is not proof of delivery. The actual prelude
                # receipt, if any, is written separately by the group dialog.
                item['response']['generated_content'] = result['content'][:4096]
        except (KeyError, ValueError, TypeError, AttributeError):
            item.clear()  # A nonstandard response cannot turn into a model or delivery failure.
        return result
    finally:
        audit._current_request.reset(token)
        if item:
            item["duration_ms"] = round(1000 * (time.monotonic() - started))
            attempts.append(item)


def _entry(policy, key, attempts, kind):
    from core.pipeline import _context_delta, _log_entry
    from core.local_time import now_local

    iterations, previous = [], []
    for i, attempt in enumerate(attempts, 1):
        system, *context = attempt["messages"]
        if system["role"] != "system" or any(
                m["role"] not in ("system", "user", "assistant") or not isinstance(m["content"], str)
                for m in attempt["messages"]):
            return None
        iteration = {k: v for k, v in attempt.items() if k != "messages"}
        iteration.update(iteration=i, active_chat_id=policy.key.chat_id, state=kind,
                         history_size=len(context), action_count=0, tool_choice="auto")
        if i == 1:
            initial, prompt = context, system["content"]
        else:
            iteration["context_delta"] = _context_delta(previous, context)
            iteration["system_prompt"] = system["content"]
        previous = context
        iterations.append(iteration)
    # Derive the trigger strictly from the truncated, rendered model input.
    triggers = []
    for message in initial:
        if message["role"] != "user":
            continue
        try:
            packet = json.loads(message["content"])
        except ValueError:
            continue
        if not isinstance(packet, dict):
            continue
        if packet.get("new"):
            triggers.append(packet.get("text", ""))
        triggers.extend(line["text"] for line in packet.get("lines", []) if line.get("trigger"))
    text = "\n".join(triggers)
    result = {
        "turn_id": key, "system_prompt": prompt, "llm_messages": initial, "llm_iterations": iterations,
        "trigger": {"kind": "message" if kind == "dialog" else "notification", "text": text},
        "timing": {"iterations": len(iterations)},
    }
    entry = _log_entry(result, text, "", policy.key.chat_id, now_local())
    return encoded(_redact(entry))


def _redact(value):
    if isinstance(value, str):
        return _SECRET.sub("[скрыто]", value)
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, dict):
        return {k: _redact(v) for k, v in value.items()}
    return value


def _allowed(conn, policy, sources, grants):
    if not (policy and policy.active and policy.permits("main")):
        return False
    target = audience.Audience(policy)
    for mid, version, seq in sources:
        event = inbox.message(conn, policy.key, mid)
        if event:
            if event.seq != seq or event.version != version or not audience.permits_original(conn, policy, event):
                return False
        else:
            row = audience.source(conn, policy.key, mid, version)
            if not row or not audience.allowed(conn, target, "message", row["chunk_id"]):
                return False
    for kind, item in grants:
        evidence = []
        if not audience.allowed(conn, target, kind, item, evidence=evidence):
            return False
        # Public facts may legally be recalled across groups. That is not
        # permission to store a second copy in this group's debugging trail.
        if any((row["chat_id"], row["topic_id"]) != policy.key.ids for row in evidence):
            return False
        if kind == "fact" and conn.execute(
                "SELECT 1 FROM memories WHERE mem_id=? AND private_origin=1", (item,)).fetchone():
            return False
    return True


def save(policy, turn_id, attempts, events, *, grants=(), kind="notification"):
    """Tie one snapshot to its final audit row; never let logging repeat an action."""
    if not attempts:
        return
    try:
        key = audit.journal_id(turn_id)
        if any(e.key != policy.key for e in events):
            return
        sources = [(*e.ref, e.seq) for e in events]
        body = _entry(policy, key, attempts, kind)
        if not body or len(body.encode()) > 256 * 1024:
            return
        with closing(db.get_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if not policy.current(conn=conn) or not _allowed(conn, policy, sources, grants):
                return
            expires = time.time() + 86400 * min(policy.options.diagnostic_days, policy.options.archive_days)
            conn.execute("""
                INSERT OR IGNORE INTO group_turn_details(log_id,chat_id,topic_id,expires,sources,grants,body)
                SELECT id,chat_id,topic_id,?,?,?,? FROM group_log
                WHERE turn_id=? AND chat_id=? AND topic_id=? AND mode='active' AND policy_version=?
                AND stage IN ('choice','turn','focus','delivery') ORDER BY id DESC LIMIT 1
            """, (expires, encoded(sources), encoded(grants), body, key, *policy.key.ids, policy.version))
            conn.execute("""
                DELETE FROM group_turn_details WHERE log_id IN (
                    SELECT log_id FROM group_turn_details ORDER BY log_id DESC LIMIT -1 OFFSET ?
                )
            """, (PIPELINE_LOG_LIMIT,))
    except Exception as exc:
        log.warning("Group detail unavailable (%s)", type(exc).__name__)


def detail(conn, row):
    """Revalidate the exact chat, policy and original revisions on every open."""
    saved = conn.execute("""
        SELECT * FROM group_turn_details WHERE log_id=? AND chat_id=? AND topic_id=? AND expires>?
    """, (row["id"], row["chat_id"], row["topic_id"], time.time())).fetchone()
    if not saved:
        return {}
    policy = policy_for(ConversationKey(row["chat_id"], row["topic_id"]), conn=conn)
    if (not policy or row["created"] + 86400 * min(policy.options.archive_days, policy.options.diagnostic_days) <= time.time()
            or policy.version != (saved["read_version"] or row["policy_version"])):
        return {}
    if not _allowed(
            conn, policy, json.loads(saved["sources"]), json.loads(saved["grants"])):
        return {}
    return json.loads(saved["body"])
