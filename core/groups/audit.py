"""Content-free reasons linked to a local admission, never an author's identity."""

import sqlite3
import time
import uuid
from contextlib import closing

from core import db

STAGES = {"event", "route", "liquid", "community", "notification", "choice", "focus", "turn", "delivery",
          "read", "night", "memory", "recovery"}
CODES = set("""
    boundary close_circle morning
    stay_in_group enter_rest review_timeout silent_timeout idle rebuild published internal incoming overload service own excluded muted sleep blocked mention reply_to_self background focused
    ignore look reply error cancelled capacity expired superseded focus_changed album coalesced
    duplicate merged queued shown silence_pause silence plain_text conflicting_actions
    forbidden_tool wrong_target invalid_arguments invalid_response unknown_ref incomplete unsafe_format
    missing_key unsupported_provider access_denied rate_limited http_error timeout provider_error
    provider_pause budget_exhausted budget_pending price_unknown internal_error
    reply_in_group enter_dialog send_message covered requeue grant_denied entry_unavailable gateway_unavailable
    confirmed failed partial pending unknown denied disabled restart restored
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
        CREATE TABLE IF NOT EXISTS group_queue_depth (
            chat_id TEXT NOT NULL REFERENCES group_access(chat_id) ON DELETE CASCADE,
            topic_id TEXT NOT NULL, policy_version TEXT NOT NULL, sampled REAL NOT NULL,
            waiting INTEGER NOT NULL, running INTEGER NOT NULL, simulated INTEGER NOT NULL,
            PRIMARY KEY(chat_id,topic_id)
        );
    """)


def trace(signal):
    """Link stages including a restored signal. Volatile shadow sequences may restart."""
    return uuid.uuid5(uuid.NAMESPACE_OID, repr((signal.policy.mode, signal.policy.version,
                       signal.event.key.ids, signal.event.received, signal.event.seq))).hex


def record(signal, stage, reason):
    """Allow only known reason codes, even for an unexpected provider response."""
    policy = signal.policy
    if stage not in STAGES:
        return
    reason = reason if reason in CODES else "error"
    try:
        with closing(db.get_conn()) as conn, conn:
            conn.execute("""
                INSERT INTO group_log(trace,created,chat_id,topic_id,mode,policy_version,stage,reason)
                SELECT ?,?,?,?,?,?,?,? WHERE EXISTS (
                    SELECT 1 FROM group_access WHERE chat_id=?
                )
            """, (trace(signal), time.time(), *policy.key.ids, policy.mode, policy.version,
                  stage, reason, policy.key.chat_id))
    except sqlite3.Error:
        # Diagnostics must not cause another attempt at an external action.
        return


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

    day = now_local().date().isoformat()
    for row in conn.execute("SELECT * FROM group_access").fetchall():
        chat = row["chat_id"]
        cutoff = now - read_options(row).diagnostic_days * 86400
        conn.execute("DELETE FROM group_log WHERE chat_id=? AND created<?", (chat, cutoff))
        conn.execute("DELETE FROM group_calls WHERE chat_id=? AND created<? AND day<?", (chat, cutoff, day))
        conn.execute("DELETE FROM group_visits WHERE chat_id=? AND ended<? AND routed=1", (chat, cutoff))
        conn.execute("DELETE FROM group_sends WHERE chat_id=? AND updated<?", (chat, cutoff))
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
