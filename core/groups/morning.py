"""One private-to-Mila overview per topic after sleep. Never replay a queue of messages."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from contextlib import closing
from dataclasses import replace
from datetime import datetime

from pytdbot import types as td

from core import db
from core.events import ConversationKey, GroupEvent
from core.groups import attention, audience, focus, inbox, notices, roster
from core.groups.normalize import normalize, provisional_key
from core.groups.policy import policy_for
from core.groups.queue import focus_snapshot
from core.groups.tokens import shorten
from core.local_time import local_zone

MAX_AGE = 12 * 3600
PER_TOPIC = 5
CAPACITY = 256


def install(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_missed (
            session TEXT NOT NULL, chat_id TEXT NOT NULL, topic_id TEXT NOT NULL,
            message_id TEXT NOT NULL, version INTEGER NOT NULL, author TEXT NOT NULL,
            sent INTEGER NOT NULL, received REAL NOT NULL, policy TEXT NOT NULL, reason TEXT NOT NULL,
            audience INTEGER NOT NULL, shown TEXT, PRIMARY KEY(chat_id,message_id)
        );
        CREATE INDEX IF NOT EXISTS idx_missed ON group_missed(chat_id,topic_id,sent);
        CREATE TABLE IF NOT EXISTS group_reviewed (
            session TEXT NOT NULL, chat_id TEXT NOT NULL, topic_id TEXT NOT NULL,
            PRIMARY KEY(session,chat_id,topic_id)
        );
    """)


def close(conn):
    """Fence visits and grants in the transaction that changes the sleep state."""
    row = conn.execute("SELECT generation FROM presence_state WHERE id=1 AND focus_topic_id IS NOT NULL").fetchone()
    if row:
        focus.close_visit(conn, row[0], "sleep")
        conn.execute("""
            UPDATE presence_state SET state='sleep', focus_chat_id=NULL, focus_topic_id=NULL,
                focus_user_name=NULL, note='', generation=generation+1, last_contact=NULL, updated_at=? WHERE id=1
        """, (datetime.now(local_zone()).isoformat(),))
    conn.execute("UPDATE group_visits SET routed=1 WHERE routed=0")
    for chat, in conn.execute("SELECT DISTINCT chat_id FROM group_notices").fetchall():
        notices.purge(conn, chat)
    conn.execute("DELETE FROM group_holds WHERE priority<=2")
    conn.execute("DELETE FROM group_bookmarks")
    conn.execute("DELETE FROM group_missed")
    conn.execute("DELETE FROM group_reviewed")


def sleeping(conn):
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='sleep_state'").fetchone():
        row = conn.execute("SELECT session_id FROM sleep_state WHERE id=1 AND state IN ('sleeping','committing')").fetchone()
        return row[0] if row else None


def remember(conn, session, policy, event, me):
    """No transcript, no remote parent fetch and no wake-up for a background line."""
    if (not session or not policy.active or not policy.current(conn=conn) or not event.candidate
            or event.forwarded or not audience.member(conn, event.key.chat_id, event.author_id)):
        return False
    if conn.execute("SELECT 1 FROM group_reviewed WHERE session=? AND chat_id=? AND topic_id=?",
                    (session, *event.key.ids)).fetchone():
        return False
    if attention.mentions_account(event, me):
        reason = "mention"
    elif event.parent_id and not inbox.deleted(conn, event.key, event.parent_id) and (
            event.parent_author == str(me.id) or conn.execute("""
                SELECT 1 FROM group_message_meta WHERE chat_id=? AND topic_id=? AND message_id=?
                AND author_id=? AND outgoing=1
            """, (*event.key.ids, event.parent_id, str(me.id))).fetchone()):
        reason = "reply_to_self"
    else:
        return False
    conn.execute("INSERT OR IGNORE INTO group_missed VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL)",
                 (session, *event.key.ids, *event.ref, event.author_id, event.sent, event.received,
                  policy.version, reason, event.audience_version))
    conn.execute("""
        DELETE FROM group_missed WHERE rowid IN (SELECT rowid FROM group_missed WHERE chat_id=? AND topic_id=?
        ORDER BY sent DESC,rowid DESC LIMIT -1 OFFSET ?)
    """, (*event.key.ids, PER_TOPIC))
    conn.execute("DELETE FROM group_missed WHERE rowid IN (SELECT rowid FROM group_missed "
                 "ORDER BY received DESC,rowid DESC LIMIT -1 OFFSET ?)", (CAPACITY,))
    return True


def _valid(conn, policy, row, now):
    if (not policy or not policy.active or not policy.current(conn=conn) or row["policy"] != policy.version
            or now - min(row["sent"], row["received"]) >= MAX_AGE
            or not audience.member(conn, row["chat_id"], row["author"])):
        return False
    return bool(conn.execute("""
        SELECT 1 FROM group_profiles g WHERE g.chat_id=? AND audience_version=?
        AND NOT EXISTS (SELECT 1 FROM group_receipts r WHERE r.chat_id=g.chat_id AND r.message_id=?
            AND (r.deleted OR r.version!=?))
    """, (row["chat_id"], row["audience"], row["message_id"], row["version"])).fetchone())


def _claim(now):
    token = uuid.uuid4().hex
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if sleeping(conn):
            return None
        inbox.prune(conn, now=now)
        conn.execute("DELETE FROM group_missed WHERE sent<=? OR received<=?", (now-MAX_AGE, now-MAX_AGE))
        while first := conn.execute("SELECT chat_id,topic_id FROM group_missed WHERE shown IS NULL "
                                    "ORDER BY received DESC LIMIT 1").fetchone():
            key = ConversationKey(*first)
            policy = policy_for(key, conn=conn)
            rows = conn.execute("""
                SELECT * FROM group_missed WHERE chat_id=? AND topic_id=? AND shown IS NULL
                ORDER BY sent DESC,rowid DESC
            """, key.ids).fetchall()
            valid = [r for r in rows if _valid(conn, policy, r, now)]
            conn.execute("UPDATE group_missed SET shown=? WHERE chat_id=? AND topic_id=? AND shown IS NULL",
                         (token, *key.ids))
            if valid and policy.permits("main"):
                conn.execute("INSERT OR IGNORE INTO group_reviewed VALUES(?,?,?)",
                             (valid[0]["session"], *key.ids))
                return token, policy, valid
            conn.execute("DELETE FROM group_missed WHERE shown=?", (token,))


async def _entry(controller, notice, row, note):
    """Fetch one expired original only after Mila asks to enter and Telegram confirms access."""
    policy, key = notice.primary.policy, notice.key
    with closing(db.get_conn()) as conn:
        event = inbox.message(conn, key, row["message_id"])
    if not event:
        async with asyncio.timeout(4):
            msg = await controller.bot.app.getMessage(chat_id=int(key.chat_id), message_id=int(row["message_id"]))
        if (not isinstance(msg, td.Message) or provisional_key(msg) != key or msg.sending_state
                or msg.scheduling_state or str(msg.id) != row["message_id"]):
            return "entry_unavailable"
        event = normalize(key, msg, str(controller.bot.me.id))
        if (event.author_kind != "unknown" or event.author_id != row["author"] or event.sent != row["sent"]
                or event.version != row["version"] or event.forwarded or event.automatic):
            return "entry_unavailable"
        event = replace(event, author_kind="user")
    now = time.time()
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not attention.awake() or not _valid(conn, policy, row, now) or focus_snapshot() != notice.focus:
            return "cancelled"
        if not inbox.current(conn, event):
            if inbox.message(conn, key, event.message_id):
                return "cancelled"
            conn.execute("DELETE FROM group_receipts WHERE chat_id=? AND message_id=? AND version=? AND deleted=0",
                         (key.chat_id, *event.ref))
            event = inbox.accept(conn, event)
        if not event or not event.candidate or event.version != row["version"]:
            return "entry_unavailable"
        claimed = conn.execute("""
            INSERT OR IGNORE INTO group_notices(id,chat_id,topic_id,seq,message_id,version,
                policy_version,reason,thread,ready,expires,shown) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        """, (notice.token, *key.ids, event.seq, *event.ref, policy.version, "morning", event.message_id,
              now, notice.expires, notice.token))
        if not claimed.rowcount:
            return "covered"
    current = replace(notice, signals=(replace(notice.primary, event=event),))
    try:
        return await controller.enter(current, note=note)
    finally:
        controller.notices.finish(current, "covered")


async def review(controller, *, now=None):
    """Claim at most once. A crash or focus change never replays an already presented summary."""
    from core.groups import turns
    from core.groups.dispatch import activity
    from core.pipeline import ThinkPipeline
    from core.tools.executor import notification_tools
    now = time.time() if now is None else now
    with closing(db.get_conn()) as conn:
        if not conn.execute("SELECT 1 FROM group_missed WHERE shown IS NULL").fetchone():
            return False
    if not attention.awake() or controller.stopped or activity()["state"] != "rest":
        return False
    claim = _claim(now)
    if not claim:
        return False
    token, policy, rows = claim
    key, latest = policy.key, rows[0]
    presented = False
    stage, outcome = "choice", "internal_error"
    try:
        route = await roster.resolve_route(controller.bot.app, key)
        if not route or not attention.awake() or not policy.current():
            return False
        event = GroupEvent(key, latest["message_id"], latest["author"], latest["sent"],
                           version=latest["version"], received=latest["received"])
        signal = attention.Signal(policy, route, event, "morning")
        notice = notices.Notice(token, (signal,), focus_snapshot(), min(latest["sent"]+MAX_AGE, now+120))
        tools = notification_tools(notice.alias, writable=False)
        if not tools:
            return False
        async with controller.model_lock:
            with closing(db.get_conn()) as conn:
                if (controller.stopped or not attention.awake() or activity()["state"] != "rest"
                        or not all(_valid(conn, policy, r, time.time()) for r in rows)):
                    return False
                from core.groups.schema import group_label
                label = group_label(conn, key.chat_id, route.title)
            preview = {"chat_alias": notice.alias, "chat_label": label, "group": shorten(route.title, 100),
                       "topic": shorten(route.topic_name, 70), "reason": "morning",
                       "missed": [{"at": datetime.fromtimestamp(r["sent"], local_zone()).isoformat(timespec="minutes"),
                                   "reason": r["reason"]} for r in rows]}
            controller.record(signal, "notification", "morning", turn_id=notice.token)
            presented = True
            choice, args = await ThinkPipeline.group_notification(notice, preview, tools)
        outcome = choice
        if choice == "enter_dialog":
            if args.get("chat_alias") != notice.alias or not notification_tools(notice.alias, writable=False):
                outcome = "forbidden_tool"
            else:
                controller.record(signal, "choice", choice, turn_id=notice.token)
                stage, outcome = "focus", "cancelled"
                async with controller.bot.messages.turn_lock:
                    if focus_snapshot() == notice.focus and attention.awake() and policy.current():
                        outcome = await _entry(controller, notice, latest, args["note"])
        return True
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except Exception:
        outcome = "internal_error"
        raise
    finally:
        # Cleanup must not discard the only trace of a presented model request.
        if presented:
            controller.record(signal, stage, outcome, turn_id=notice.token)
            turns.save(policy, notice.token, notice.attempts, notice.displayed)
        with closing(db.get_conn()) as conn, conn:
            conn.execute("DELETE FROM group_missed WHERE shown=?", (token,))


async def run(controller):
    while not controller.stopped:
        try:
            if await review(controller):
                await asyncio.sleep(.5)
                continue
        except Exception as exc:
            logging.getLogger(__name__).error("Morning overview skipped (%s)", type(exc).__name__)
        await asyncio.sleep(5)
