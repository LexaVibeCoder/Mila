"""Project safe group summaries and authorized details into the turn journal."""

import re
import time
from contextlib import closing
from datetime import datetime, timezone

from core import db
from core.groups import audit, turns
from core.groups.policy import read_options
from core.local_time import local_zone
from core.pipeline_logs import PIPELINE_LOG_LIMIT


def _code(value):
    return value if value in audit.CODES else "error"


def _iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).astimezone(local_zone()).isoformat()


def _status(row, outcome):
    if outcome in {"cancelled", "covered", "requeue", "rebuild", "pending", "unknown"}:
        return "unconfirmed"
    if row["stage"] == "choice" and row["mode"] == "active" and outcome in {"send_message", "enter_dialog", "plain_text", "reply_in_group"}:
        # A choice is written before the delivery/focus result. Don't claim success yet.
        return "unconfirmed"
    if outcome in {"silence", "enter_dialog", "send_message", "confirmed",
                   "reply_in_group", "stay_in_group", "enter_rest", "muted"}:
        return "success"
    if outcome == "plain_text" and row["stage"] == "turn":
        return "success"
    return "error"


def _steps(conn, row, since):
    # With a batched reply each source has a copy of the same decision. Keep
    # only one copy in the turn viewer; the per-event log remains untouched.
    field = "turn_id" if row["turn_id"] else "trace"
    steps = []
    for step in conn.execute(f"""
        SELECT created, stage, reason FROM group_log
        WHERE {field}=? AND chat_id=? AND topic_id=? AND created>=? AND mode=?
        AND turn_id IS ? ORDER BY id
    """, (row["key"], row["chat_id"], row["topic_id"], since, row["mode"], row["turn_id"])):
        stage, reason = step["stage"], _code(step["reason"])
        if stage not in audit.STAGES:
            continue
        if steps and (steps[-1]["stage"], steps[-1]["reason"]) == (stage, reason):
            continue
        steps.append({"at": _iso(step["created"]), "stage": stage, "reason": reason})
    return steps


def group_turns(chat_id=None, *, selected=None, include_details=False):
    """Read the latest decisions, not ordinary incoming events or background triage."""
    now = time.time()
    items = []
    with closing(db.get_conn()) as conn:
        conn.execute("BEGIN")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='group_log'").fetchone():
            return []
        for access in conn.execute("""
            SELECT a.*, c.chat_name FROM group_access a LEFT JOIN chats c USING(chat_id)
            WHERE (c.chat_kind IS NULL OR c.chat_kind!='private') AND (? IS NULL OR a.chat_id=?)
        """, (chat_id, chat_id)):
            since = now - read_options(access).diagnostic_days * 86400
            # Before turn IDs, there was only an event trace. Never guess which
            # historical messages were handled together using their timestamps.
            rows = conn.execute("""
                WITH turns AS (
                    SELECT coalesce(turn_id,trace) AS key, max(id) AS last_id,
                           max(CASE WHEN stage='choice' THEN id END) AS choice_id,
                           max(stage='turn') AS dialog
                    FROM group_log
                    WHERE chat_id=? AND created>=? AND mode IN ('active','shadow')
                      AND stage IN ('choice','turn','focus','delivery')
                      AND (? IS NULL OR coalesce(turn_id,trace)=?)
                    GROUP BY key,topic_id,mode
                    HAVING choice_id IS NOT NULL OR dialog
                    ORDER BY last_id DESC LIMIT ?
                )
                SELECT t.key, t.dialog, a.id, a.turn_id, a.chat_id, a.topic_id, a.mode,
                       a.created, a.stage, a.reason, a.policy_version, choice.reason AS decision
                FROM turns t JOIN group_log a ON a.id=t.last_id
                LEFT JOIN group_log choice ON choice.id=t.choice_id
                ORDER BY a.id DESC
            """, (access["chat_id"], since, selected, selected, PIPELINE_LOG_LIMIT))
            for row in rows:
                if not re.fullmatch(r"[a-f0-9]{32}", row["key"]) or not re.fullmatch(r"[0-9]{1,10}", row["topic_id"]):
                    continue
                outcome = _code(row["reason"])
                decision = _code(row["decision"]) if row["decision"] else None
                status = _status(row, outcome)
                group = {
                    "topic": row["topic_id"], "mode": row["mode"], "status": status,
                    "kind": "legacy" if not row["turn_id"] else "dialog" if row["dialog"] else "notification",
                    "decision": decision, "outcome": outcome,
                }
                if selected:
                    group["steps"] = _steps(conn, row, since)
                    if not include_details:
                        group["restricted"] = True
                detail = turns.detail(conn, row) if selected and include_details else {}
                items.append({
                    **detail, "_saved_ns": round(row["created"] * 1_000_000_000),
                    "filename": "group_" + row["key"], "timestamp": _iso(row["created"]),
                    "chat_id": row["chat_id"], "display_name": access["chat_name"] or "",
                    "user_id": "", "user_message": detail.get("user_message", ""), "group": group,
                    "success": status == "success", "error": outcome if status == "error" else None,
                    "actions_count": int(decision in {"enter_dialog", "send_message", "reply_in_group",
                                                      "enter_rest", "stay_in_group", "mute_chat"}),
                })
    return items
