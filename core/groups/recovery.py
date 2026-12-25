"""Bot-only restart fence. A second Observatory process must never reset a live visit."""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import closing
from datetime import datetime, timezone

from pytdbot import types as td

from core import db
from core.events import ConversationKey
from core.groups import archive, attention, audit, bookmarks, focus, inbox, notices, outbox, roster
from core.groups.normalize import normalize, provisional_key
from core.groups.policy import policy_for
from core.tg_adapter import group_send_result

log = logging.getLogger(__name__)


def _fresh(conn, row, policy, now):
    if (not policy or not policy.active or row["policy_version"] != policy.version
            or row["shown"] is not None or row["granted"] or row["expires"] <= now):
        return None
    event = inbox.message(conn, policy.key, row["message_id"])
    if (not event or not event.candidate or event.version != row["version"] or event.seq != row["seq"]
            or event.received > now or row["reason"] not in ("liquid", "reply_to_self", "mention")):
        return None
    # Quiet initiative is claimed once in the group marker and deliberately
    # excluded above: never replay an unsolicited message across restart.
    ttl = notices.NORMAL_TTL if row["reason"] == "liquid" else notices.DIRECT_TTL
    return event if now - event.received < ttl else None


def prepare():
    """Run after sleep recovery and before accepting new events, without any Telegram calls."""
    now = time.time()
    keys = {}
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        for generation, in conn.execute("SELECT generation FROM group_visits WHERE ended IS NULL").fetchall():
            focus.close_visit(conn, generation, "restart")
        conn.execute("UPDATE group_visits SET routed=1 WHERE routed=0")
        conn.execute("""
            UPDATE presence_state SET state=CASE WHEN state='dialog' THEN 'rest' ELSE state END,
                focus_chat_id=NULL,focus_topic_id=NULL,focus_user_name=NULL,last_contact=NULL,
                note='',generation=generation+1,updated_at=?
            WHERE id=1 AND focus_topic_id IS NOT NULL
        """, (datetime.now(timezone.utc).isoformat(),))
        conn.execute("DELETE FROM group_holds WHERE priority>=3")
        conn.execute("DELETE FROM group_queue_depth")
        conn.execute("UPDATE group_calls SET status='interrupted' WHERE status='pending'")
        audit.prune(conn, now)
        bookmarks.prune(conn, now)
        inbox.prune(conn, now=now, startup=True)
        awake = attention.awake()
        for row in conn.execute("""
            SELECT * FROM group_notices ORDER BY (reason IN ('mention','reply_to_self')) DESC,seq DESC
        """).fetchall():
            key = ConversationKey(row["chat_id"], row["topic_id"])
            policy = policy_for(key, conn=conn) if awake else None
            if (not _fresh(conn, row, policy, now) or
                    key not in keys and len(keys) >= notices.CAPACITY):
                notices._drop(conn, row["id"])
                continue
            keys[key] = policy
            conn.execute("UPDATE group_notices SET recovering=1 WHERE id=?", (row["id"],))
        conn.execute("DELETE FROM group_holds WHERE priority=2 AND NOT EXISTS "
                     "(SELECT 1 FROM group_notices n WHERE n.id=group_holds.owner)")
        if awake:
            for chat, topic, version in conn.execute("""
                SELECT DISTINCT chat_id,topic_id,policy_version FROM group_sends
                WHERE status IN ('unknown','pending') AND created<=?
            """, (now,)):
                key = ConversationKey(chat, topic)
                policy = policy_for(key, conn=conn)
                if policy and policy.active and version == policy.version:
                    keys[key] = policy
    return [(policy, now) for policy in keys.values()]


def _release(controller, policy, route):
    key, queue = policy.key, controller.notices
    restored = []
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        eligible = (route and route.key == key and not controller.stopped and attention.awake() and policy.current(conn=conn)
                    and conn.execute("""
                        SELECT 1 FROM group_profiles JOIN chats USING(chat_id) JOIN group_topics USING(chat_id)
                        WHERE chat_id=? AND topic_id=? AND telegram_group_id=? AND chat_kind=?
                    """, (*key.ids, route.telegram_group_id, route.kind)).fetchone())
        for row in conn.execute("""
            SELECT * FROM group_notices WHERE chat_id=? AND topic_id=? AND recovering=1
        """, key.ids).fetchall():
            room = key in queue.routes or len(queue.routes) < notices.CAPACITY
            event = _fresh(conn, row, policy, time.time()) if eligible and room else None
            signal = attention.Signal(policy, route, event, row["reason"]) if event else None
            if not signal or not signal.valid(controller):
                notices._drop(conn, row["id"])
                continue
            conn.execute("UPDATE group_notices SET recovering=0 WHERE id=?", (row["id"],))
            restored.append(signal)
    if restored:
        queue.routes[key] = policy, route
        queue.changed.set()
        for signal in restored:
            controller.record(signal, "recovery", "restored")
    return bool(eligible)


def _settle(controller, policy, row, message):
    if (not isinstance(message, td.Message) or not message.is_outgoing
            or provisional_key(message) != policy.key or not attention.awake()):
        return
    result = group_send_result(message, policy.key, row["parent_id"])
    if result.status == "unknown":
        return
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        stored = conn.execute("SELECT * FROM group_sends WHERE turn_id=? AND part=? AND status IN ('pending','unknown')",
                              (row["turn_id"], row["part"])).fetchone()
        if not stored or controller.stopped or not policy.current(conn=conn):
            return
        if outbox._settle(conn, stored, result) == "confirmed":
            me = controller.bot.me
            event = normalize(policy.key, message, str(me.id))
            if event.author_kind == "self":
                current = inbox.accept(conn, event) or inbox.message(conn, policy.key, event.message_id)
                if current and current.outgoing:
                    archive.save(conn, current, me, generation=stored["generation"])


async def _reconcile(controller, policy, started):
    """Match only TDLib identifiers. Never guess from text, timing or the last outgoing line."""
    key, client = policy.key, controller.bot.app
    with closing(db.get_conn()) as conn:
        rows = conn.execute("""
            SELECT * FROM group_sends WHERE chat_id=? AND topic_id=? AND policy_version=? AND created<=?
            AND status IN ('unknown','pending') ORDER BY created DESC
        """, (*key.ids, policy.version, started)).fetchall()
    pending = None
    for row in rows:
        if controller.stopped or not policy.current() or not attention.awake():
            return
        try:
            if row["temporary_id"]:
                message = await client.getMessageLocally(
                    chat_id=int(key.chat_id), message_id=int(row["temporary_id"]))
            else:
                if pending is None:
                    history = await client.getChatHistory(chat_id=int(key.chat_id), limit=50, only_local=True)
                    pending = {getattr(m.sending_state, "sending_id", None): m
                               for m in getattr(history, "messages", []) if m.is_outgoing and provisional_key(m) == key}
                message = pending.get(row["sending_id"])
            _settle(controller, policy, row, message)
        except Exception as exc:
            log.warning("Outgoing still uncertain (%s)", type(exc).__name__)


async def restore(controller, recovered):
    """Resolve each destination afresh. Release only keys that survived both checks."""
    for policy, started in recovered:
        if controller.stopped:
            return
        route = None
        try:
            if policy.current() and attention.awake():
                async with asyncio.timeout(8):
                    route = await roster.resolve_route(controller.bot.app, policy.key)
        except Exception as exc:
            log.warning("Group restore skipped (%s)", type(exc).__name__)
        if _release(controller, policy, route):
            try:
                async with asyncio.timeout(8):
                    await _reconcile(controller, policy, started)
            except TimeoutError:
                log.warning("Local outgoing check timed out")
