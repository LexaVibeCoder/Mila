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
    ignore look reply error cancelled capacity expired superseded focus_changed album
    duplicate merged queued shown silence_pause silence plain_text conflicting_actions
    forbidden_tool wrong_target invalid_arguments invalid_response unknown_ref incomplete
    missing_key unsupported_provider access_denied rate_limited http_error timeout provider_error
    provider_pause budget_exhausted budget_pending price_unknown internal_error
    reply_in_group enter_dialog send_message covered requeue grant_denied entry_unavailable gateway_unavailable
    confirmed failed partial pending unknown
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
