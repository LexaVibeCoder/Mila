"""Write-ahead protection for group sends and TDLib's asynchronous acknowledgements."""
from __future__ import annotations

import secrets
import time
from contextlib import closing

from core import db
from core.events import ConversationKey
from core.tg_adapter import GroupSendResult, group_send_error, group_send_result


def install(conn):
    """No drafts or message text. A reservation is uncertain until resolved."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_sends (
            turn_id TEXT NOT NULL, part INTEGER NOT NULL, total INTEGER NOT NULL,
            chat_id TEXT NOT NULL, topic_id TEXT NOT NULL, policy_version TEXT NOT NULL,
            via TEXT NOT NULL, parent_id TEXT NOT NULL, sending_id INTEGER NOT NULL,
            temporary_id TEXT, confirmed_id TEXT, status TEXT NOT NULL,
            created REAL NOT NULL, updated REAL NOT NULL,
            PRIMARY KEY(turn_id, part), UNIQUE(chat_id,temporary_id), UNIQUE(chat_id,confirmed_id)
        );
        CREATE INDEX IF NOT EXISTS idx_sends_pending ON group_sends(chat_id,status,updated);
        CREATE TABLE IF NOT EXISTS group_send_pause (
            chat_id TEXT PRIMARY KEY, until REAL NOT NULL
        );
    """)
    from core.groups.schema import add_columns
    add_columns(conn, "group_sends", generation="INTEGER", activity_revoked="INTEGER NOT NULL DEFAULT 0",activity_generation="INTEGER")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_group_sends_activity_generation ON group_sends(activity_generation)")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='group_receipts'").fetchone():
        conn.execute("UPDATE group_sends SET activity_revoked=1 WHERE confirmed_id IS NOT NULL AND EXISTS(SELECT 1 FROM group_receipts r WHERE r.chat_id=group_sends.chat_id AND r.message_id=group_sends.confirmed_id AND r.deleted)")


def _pause(conn, chat, seconds):
    if seconds > 0:
        conn.execute("""
            INSERT INTO group_send_pause VALUES(?,?)
            ON CONFLICT(chat_id) DO UPDATE SET until=max(until, excluded.until)
        """, (chat, time.time() + seconds))


def pause(chat: str, seconds: float):
    """Persist Telegram's pause across topics and restarts."""
    with closing(db.get_conn()) as conn, conn:
        _pause(conn, chat, seconds)


def paused(conn, chat):
    return bool(conn.execute("SELECT 1 FROM group_send_pause WHERE chat_id=? AND until>?",
                             (chat, time.time())).fetchone())


def limited(conn, plan) -> bool:
    """Bound logical sends per group, with all topics sharing the window."""
    cap = plan.policy.options.sends_per_minute
    if cap is None:
        return False
    used = conn.execute("""
        SELECT count(*) FROM group_sends WHERE chat_id=? AND part=0 AND created>? AND turn_id!=?
    """, (plan.key.chat_id, time.time()-60, plan.turn_id)).fetchone()[0]
    return used >= cap


def previous(turn_id: str) -> str | None:
    """A consumed plan is not a request to resume a partially delivered draft."""
    with closing(db.get_conn()) as conn:
        row = conn.execute("""
            SELECT total, sum(status='confirmed'), status FROM group_sends
            WHERE turn_id=? GROUP BY turn_id
        """, (turn_id,)).fetchone()
        if not row:
            return None
        return ("confirmed" if row[0] == row[1] else "partial" if row[1] else row[2])


def reserve(plan, part: int) -> int | None:
    """Admit one and only one network call for each part of the original plan."""
    now = time.time()
    sending_id = secrets.randbelow(2**31 - 1) + 1
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not plan.policy.current(conn=conn) or paused(conn, plan.key.chat_id) or limited(conn, plan):
            return None
        inserted = conn.execute("""
            INSERT OR IGNORE INTO group_sends(turn_id,part,total,chat_id,topic_id,policy_version,
                                             via,parent_id,sending_id,status,created,updated,generation,activity_generation)
            VALUES(?,?,?,?,?,?,?,?,?,'unknown',?,?,?,?)
        """, (plan.turn_id, part, len(plan.parts), *plan.key.ids, plan.policy.version, plan.via,
              plan.parent.message_id if plan.parent and not part else "", sending_id, now, now,
              plan.focus[-1] if not plan.notice else None,
              plan.focus[-1] if not plan.notice else conn.execute("SELECT generation FROM presence_state WHERE id=1").fetchone()[0]))
        return sending_id if inserted.rowcount else None


def _settle(conn, row, result):
    if row["status"] not in ("unknown", "pending"):
        return row["status"]
    _pause(conn, row["chat_id"], result.retry_after)
    if result.status == "unknown":
        return row["status"]
    ok = conn.execute("""
        UPDATE OR IGNORE group_sends SET status=?, temporary_id=coalesce(temporary_id,?),
            confirmed_id=?, updated=? WHERE turn_id=? AND part=?
    """, (result.status, result.temporary_id or None, result.confirmed_id or None,
          time.time(), row["turn_id"], row["part"])).rowcount
    if ok and result.status == "confirmed":
        conn.execute("""UPDATE group_sends SET activity_revoked=1 WHERE turn_id=? AND part=? AND EXISTS(
                     SELECT 1 FROM group_receipts r WHERE r.chat_id=group_sends.chat_id AND r.message_id=group_sends.confirmed_id AND r.deleted)""",(row['turn_id'],row['part']))
        from core.groups import exchanges, focus
        from core.groups.policy import policy_for
        from core.groups.attention import awake
        from core.needs.tracker import get_tracker
        key = ConversationKey(row["chat_id"], row["topic_id"])
        policy = policy_for(key, conn=conn)
        if not policy or not policy.active or policy.version != row["policy_version"] or not awake():
            return result.status
        if row["generation"] is not None:
            focus.contact(conn, row["generation"], time.time())
        if result.confirmed_id and conn.execute("""
            UPDATE group_message_meta SET turn_id=? WHERE chat_id=? AND topic_id=? AND message_id=?
            AND outgoing=1 AND author_kind='self'
        """, (row["turn_id"], row["chat_id"], row["topic_id"], result.confirmed_id)).rowcount:
            exchanges.observe(conn, key, result.confirmed_id)
        get_tracker().group_activity(spoke=True)
    return result.status if ok else row["status"]


def settle(plan, part: int, result: GroupSendResult) -> str:
    """A late network return cannot overwrite a definitive update."""
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM group_sends WHERE turn_id=? AND part=?",
                           (plan.turn_id, part)).fetchone()
        return _settle(conn, row, result) if row else "unknown"


def bind_pending(message):
    """updateNewMessage can win the race with sendMessage's return or cancellation."""
    from core.groups.normalize import provisional_key

    sending_id = getattr(message.sending_state, "sending_id", None)
    if not sending_id or not (key := provisional_key(message)) or not message.id:
        return
    with closing(db.get_conn()) as conn, conn:
        conn.execute("""
            UPDATE OR IGNORE group_sends SET temporary_id=?, status='pending', updated=?
            WHERE chat_id=? AND topic_id=? AND sending_id=? AND status='unknown' AND temporary_id IS NULL
        """, (str(message.id), time.time(), *key.ids, sending_id))


def acknowledge(update, *, failed=False) -> str | None:
    """Resolve a known temporary ID once, without routing by a guessed recipient."""
    message = update.message
    if not message or not message.is_outgoing or not update.old_message_id:
        return None
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM group_sends WHERE chat_id=? AND temporary_id=?",
                           (str(message.chat_id), str(update.old_message_id))).fetchone()
        if not row:
            return None
        result = group_send_result(message, ConversationKey(row["chat_id"], row["topic_id"]), row["parent_id"])
        if failed:
            error = group_send_error(update.error)
            delay = max(result.retry_after, error.retry_after)
            result = GroupSendResult("rate_limited" if delay else "failed", retry_after=delay)
        return _settle(conn, row, result)
