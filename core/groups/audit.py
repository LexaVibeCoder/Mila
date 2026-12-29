"""Content-free reasons linked to a local admission, never an author's identity."""

import json
import sqlite3
import time
import uuid
from contextlib import closing
from contextvars import ContextVar

from core import db
from core.groups.schema import add_columns

STAGES = {"event", "route", "liquid", "community", "notification", "choice", "focus", "turn", "delivery",
          "read", "night", "memory", "recovery"}
CODES = set("""
    boundary close_circle morning quiet_initiative
    mute_chat stay_in_group enter_rest review_timeout silent_timeout idle rebuild published internal incoming overload service own excluded muted sleep blocked mention reply_to_self background focused
    ignore look reply error cancelled capacity expired superseded focus_changed album coalesced
    duplicate merged queued shown silence_pause silence plain_text conflicting_actions
    forbidden_tool wrong_target invalid_arguments invalid_response unknown_ref incomplete unsafe_format
    missing_key unsupported_provider access_denied rate_limited http_error timeout provider_error
    provider_pause budget_exhausted budget_pending price_unknown internal_error
    reply_in_group enter_dialog send_message covered requeue grant_denied entry_unavailable gateway_unavailable
    confirmed failed partial pending unknown denied disabled restart restored prelude_failed
""".split())


def install(conn):
    """The chat key scopes access. The trace key never contains a Telegram message ID."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, trace TEXT NOT NULL, created REAL NOT NULL,
            chat_id TEXT NOT NULL, topic_id TEXT NOT NULL, mode TEXT NOT NULL,
            policy_version TEXT NOT NULL, stage TEXT NOT NULL, reason TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_group_trace ON group_log(trace,id);
        CREATE INDEX IF NOT EXISTS idx_group_log_time ON group_log(chat_id,created);
        CREATE INDEX IF NOT EXISTS idx_group_log_recent ON group_log(chat_id,id);
        CREATE TABLE IF NOT EXISTS group_turn_details (
            log_id INTEGER PRIMARY KEY REFERENCES group_log(id) ON DELETE CASCADE,
            chat_id TEXT NOT NULL, topic_id TEXT NOT NULL, expires REAL NOT NULL,
            sources TEXT NOT NULL, grants TEXT NOT NULL, body TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_turn_details_chat ON group_turn_details(chat_id,log_id);
        CREATE TABLE IF NOT EXISTS group_queue_depth (
            chat_id TEXT NOT NULL REFERENCES group_access(chat_id) ON DELETE CASCADE,
            topic_id TEXT NOT NULL, policy_version TEXT NOT NULL, sampled REAL NOT NULL,
            waiting INTEGER NOT NULL, running INTEGER NOT NULL, simulated INTEGER NOT NULL,
            PRIMARY KEY(chat_id,topic_id)
        );
    """)

    # executescript ends the previous transaction. Bot and Observatory can
    # start together against an old DB, so lock before inspecting the columns.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        add_columns(conn, "group_log", turn_id="TEXT")
        add_columns(conn, "group_turn_details", read_version="TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_group_turn ON group_log(turn_id,id) WHERE turn_id IS NOT NULL")


def trace(signal):
    """Link stages including a restored signal. Volatile shadow sequences may restart."""
    parts = (signal.policy.mode, signal.policy.version, signal.event.key.ids,
             signal.event.received, signal.event.seq)
    # A quiet follow-up on an earlier message is not that message's original event.
    if signal.reason == "quiet_initiative":
        parts += ("quiet_initiative",)
    return uuid.uuid5(uuid.NAMESPACE_OID, repr(parts)).hex


# Bound only while one active group's main model is invoked. Never accept
# a transport payload, headers, provider-specific metadata or private history.
_current_request: ContextVar[dict | None] = ContextVar("group_journal_request", default=None)


def _trace_message(message):
    from core.action_journal import strip_activity,ACTIVITY_BEGIN
    content = message["content"]
    if isinstance(content,str):
        # Data records may contain arbitrary text, including literal markers.
        # Parse these before redacting; never truncate valid JSON content.
        try:
            packet=json.loads(content) if content.lstrip().startswith('{') else None
        except (TypeError,ValueError):
            packet=None
        if isinstance(packet,dict):
            keys=('private_memory','entry_note','self_activity','activity_places')
            if any(k in packet for k in keys):
                for key in keys:
                    packet.pop(key,None)
                content=json.dumps(packet,ensure_ascii=False,separators=(',',':'))
        elif message['role'] in ('system','developer') or ACTIVITY_BEGIN+'\nМои недавние действия' in content:
            content=strip_activity(content)
    return {"role":message["role"],"content":content}


def request(messages, tools, *, model, max_tokens=None, temperature=None, reasoning_effort=None):
    """Note the logical request after model-specific prompt adjustments."""
    current = _current_request.get()
    if current is None:
        return
    try:
        current.update(
            messages=[_trace_message(m) for m in messages],
            tools=[tool["function"]["name"] for tool in (tools or [])],
            model=model, max_tokens=max_tokens, temperature=temperature, reasoning_effort=reasoning_effort,
        )
    except (KeyError, TypeError, AttributeError, ValueError):
        current.clear()  # Unknown transport shape: skip this snapshot, not the turn.


def journal_id(turn_id):
    """Never expose live grant/hold tokens in a journal link."""
    return uuid.uuid5(uuid.NAMESPACE_OID, "group-turn:" + turn_id).hex


def _record(policy, trace_id, stage, reason, *, turn_id=None):
    if stage not in STAGES:
        return
    reason = reason if reason in CODES else "error"
    key = journal_id(turn_id) if turn_id else None
    try:
        with closing(db.get_conn()) as conn, conn:
            conn.execute("""
                INSERT INTO group_log(trace,created,chat_id,topic_id,mode,policy_version,stage,reason,turn_id)
                SELECT ?,?,?,?,?,?,?,?,? WHERE EXISTS (
                    SELECT 1 FROM group_access WHERE chat_id=?
                )
            """, (trace_id, time.time(), *policy.key.ids, policy.mode, policy.version,
                  stage, reason, key, policy.key.chat_id))
    except sqlite3.Error:
        # Diagnostics must not cause another attempt at an external action.
        return


def record(signal, stage, reason, *, turn_id=None):
    """Allow only known reason codes, even for an unexpected provider response."""
    return _record(signal.policy, trace(signal), stage, reason, turn_id=turn_id)


def record_selected(policy, stage, reason, *, turn_id):
    """An independently opened empty topic has a turn, not an invented event."""
    return _record(policy, journal_id(turn_id), stage, reason, turn_id=turn_id)


def finish_waiting(conn, chat_id, *, reason="cancelled", topic_id=None):
    """Record withdrawal for unshown notices in the same transaction as revocation."""
    conn.execute("""
        INSERT INTO group_log(trace,created,chat_id,topic_id,mode,policy_version,stage,reason)
        SELECT trace,?,chat_id,topic_id,'active',policy_version,'notification',?
        FROM group_notices WHERE chat_id=? AND (? IS NULL OR topic_id=?)
        AND shown IS NULL AND trace IS NOT NULL
    """, (time.time(), reason if reason in CODES else "error", chat_id, topic_id, topic_id))


def prune(conn, now):
    """Bound diagnostics separately from history. Never release today's spend by pruning."""
    from core.groups.policy import read_options
    from core.local_time import now_local

    conn.execute("DELETE FROM group_turn_details WHERE expires<=?", (now,))
    day = now_local().date().isoformat()
    for row in conn.execute("SELECT * FROM group_access").fetchall():
        chat = row["chat_id"]
        cutoff = now - read_options(row).diagnostic_days * 86400
        conn.execute("DELETE FROM group_log WHERE chat_id=? AND created<?", (chat, cutoff))
        conn.execute("DELETE FROM group_calls WHERE chat_id=? AND created<? AND day<?", (chat, cutoff, day))
        conn.execute("DELETE FROM group_visits WHERE chat_id=? AND ended<? AND routed=1", (chat, cutoff))
        conn.execute("DELETE FROM group_sends WHERE chat_id=? AND updated<?", (chat, cutoff))
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='action_journal'").fetchone():
            conn.execute("""DELETE FROM action_journal WHERE chat_id=? AND topic_id IS NOT NULL
                AND generation IS NOT NULL AND NOT EXISTS(SELECT 1 FROM group_visits v WHERE v.generation=action_journal.generation)
                AND unixepoch(created_at)<?""",(chat,cutoff))
            conn.execute("""DELETE FROM action_journal WHERE chat_id=? AND topic_id IS NOT NULL
                AND kind IN ('read','search_memory','inspect_media','mute_chat','stay_in_group','empty_check','open_failed')
                AND unixepoch(created_at)<?""",(chat,cutoff))
            conn.execute("""UPDATE action_journal SET prev_chat_id=NULL,prev_topic_id=NULL,prev_chat_name=NULL,prev_chat_alias=NULL
                WHERE prev_chat_id=? AND prev_topic_id IS NOT NULL AND unixepoch(created_at)<?""",(chat,cutoff))
        conn.execute("""
            DELETE FROM group_log WHERE chat_id=? AND id<=(
                SELECT id FROM group_log WHERE chat_id=? ORDER BY id DESC LIMIT 1 OFFSET 100000
            )
        """, (chat, chat))
    conn.execute("DELETE FROM group_queue_depth WHERE sampled<?", (now-6,))
    conn.execute("DELETE FROM group_cooldowns WHERE until<=?", (now,))
    conn.execute("DELETE FROM group_send_pause WHERE until<=?", (now,))
    conn.execute("DELETE FROM group_provider_pause WHERE until<=?", (now,))
    conn.execute("DELETE FROM group_notices WHERE expires<=?", (now,))
    conn.execute("DELETE FROM group_episode_retry WHERE retry_at<=?", (now,))


def history(conn, chat, *, since, topic=None, before=None, limit=50):
    """Page by the latest observed step, returning only actual, allow-listed decisions."""
    rows = conn.execute("""
        WITH latest AS (
            SELECT trace, max(id) AS last FROM group_log
            WHERE chat_id=? AND created>=? AND (? IS NULL OR topic_id=?) GROUP BY trace
            HAVING (? IS NULL OR max(id)<?) ORDER BY last DESC LIMIT ?
        )
        SELECT l.*,latest.last FROM latest JOIN group_log l USING(trace)
        WHERE l.chat_id=? AND l.created>=? ORDER BY latest.last DESC,l.id
    """, (chat, since, topic, topic, before, before, limit, chat, since))
    traces = {}
    for row in rows:
        if row["stage"] not in STAGES:
            continue
        data = traces.setdefault(row["trace"], {
            "id": row["trace"], "topic": row["topic_id"], "mode": row["mode"],
            "version": row["policy_version"], "last": row["last"], "steps": [], "liquid": "none",
        })
        code = row["reason"] if row["reason"] in CODES else "error"
        if row["stage"] == "route" and code in ("focused", "mention", "reply_to_self"):
            data["liquid"] = "bypassed" if code == "focused" else "direct"
        elif row["stage"] == "liquid":
            if code in ("ignore", "look", "reply"):
                data["liquid"] = "decided"
            elif code in ("error", "timeout", "http_error", "provider_error", "invalid_response", "internal_error"):
                data["liquid"] = "error"
        data["steps"].append({"at": row["created"], "stage": row["stage"], "reason": code})
    return list(traces.values())
