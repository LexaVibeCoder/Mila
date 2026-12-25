"""One waiting notification per conversation, with independently versioned reasons."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field

from core.events import ConversationKey, GroupEvent, GroupRoute
from core.groups import audience, audit, bookmarks, inbox
from core.groups.attention import Signal
from core.groups.policy import Policy
from core.groups.queue import focus_snapshot
from core.groups.schema import add_columns

MERGE = 2
NORMAL_TTL = 120
DIRECT_TTL = 900
AUTHOR_PAUSE = 30
SILENCE_PAUSE = 300
CAPACITY = 128
MAX_REASONS = 32


def install(conn):
    """Use one durable reference per reason, with no copy of the message."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_notices (
            id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, topic_id TEXT NOT NULL,
            seq INTEGER NOT NULL, message_id TEXT NOT NULL, version INTEGER NOT NULL,
            policy_version TEXT NOT NULL, reason TEXT NOT NULL, thread TEXT NOT NULL,
            ready REAL NOT NULL, expires REAL NOT NULL, shown TEXT,
            UNIQUE(chat_id, topic_id, seq)
        );
        CREATE INDEX IF NOT EXISTS idx_notices_pending ON group_notices(chat_id,topic_id,shown,ready);
        CREATE TABLE IF NOT EXISTS group_cooldowns (
            chat_id TEXT NOT NULL, topic_id TEXT NOT NULL, kind TEXT NOT NULL,
            subject TEXT NOT NULL, until REAL NOT NULL,
            PRIMARY KEY(chat_id, topic_id, kind, subject)
        );
    """)
    add_columns(conn, "group_notices", granted="INTEGER NOT NULL DEFAULT 0", trace="TEXT",
                recovering="INTEGER NOT NULL DEFAULT 0")


def _drop(conn, row_id):
    inbox.release(conn, row_id)
    conn.execute("DELETE FROM group_notices WHERE id=?", (row_id,))


def _cooldown(conn, key, kind, subject):
    row = conn.execute("""
        SELECT until FROM group_cooldowns WHERE chat_id=? AND topic_id=? AND kind=? AND subject=?
    """, (*key.ids, kind, subject)).fetchone()
    return row[0] if row else 0


def _pause(conn, key, kind, subject, until):
    conn.execute("INSERT OR REPLACE INTO group_cooldowns VALUES (?,?,?,?,?)",
                 (*key.ids, kind, subject, until))


def purge(conn, chat_id: str, *, key: ConversationKey | None = None, through: int | None = None):
    """Cancel all or only the notification sources covered by an entry snapshot."""
    sql, args = "SELECT id FROM group_notices WHERE chat_id=?", [chat_id]
    if key is not None:
        sql += " AND topic_id=?"
        args.append(key.topic_id)
    if through is not None:
        sql += " AND seq<=?"
        args.append(through)
    for (row_id,) in conn.execute(sql, args).fetchall():
        _drop(conn, row_id)


@dataclass(frozen=True)
class Notice:
    """Frozen selection. Completing it cannot consume a new arrival."""
    token: str
    signals: tuple[Signal, ...]
    focus: tuple
    expires: float
    clarifications: tuple[GroupEvent, ...] = ()
    displayed: tuple[GroupEvent, ...] = ()
    attempts: list[dict] = field(default_factory=list, compare=False, repr=False)

    @property
    def alias(self) -> str:
        return "group_" + self.token[:12]

    @property
    def primary(self) -> Signal:
        return next((signal for signal in self.signals if signal.direct), self.signals[0])

    @property
    def key(self) -> ConversationKey:
        return self.primary.event.key

    def valid(self, controller, now=None) -> bool:
        now = time.time() if now is None else now
        if self.expires <= now or not all(s.valid(controller) for s in self.signals):
            return False
        with controller.stores.open(self.primary.policy) as conn:
            if not all(audience.permits_original(conn, self.primary.policy, row)
                       for row in self.clarifications):
                return False
            return conn.execute("SELECT count(*) FROM group_notices WHERE shown=?",
                                (self.token,)).fetchone()[0] == len(self.signals)


class Notices:
    """Merge signals while preserving FIFO fairness within priority bands."""

    def __init__(self, controller, *, clock=time.time):
        self.controller = controller
        self.clock = clock
        self.routes: OrderedDict[ConversationKey, tuple[Policy, GroupRoute]] = OrderedDict()
        self.changed = asyncio.Event()
        self._last_chat = None

    def enqueue(self, signal: Signal) -> str:
        policy, event = signal.policy, signal.event
        key = event.key
        now = self.clock()
        if signal.reason == "quiet_initiative":
            from core.groups import initiative
            expires = min(now + NORMAL_TTL, event.received + initiative.MAX_AGE)
        else:
            expires = event.received + (DIRECT_TTL if signal.direct else NORMAL_TTL)
        if expires <= now or not signal.valid(self.controller):
            return "expired" if expires <= now else "cancelled"
        if key not in self.routes and len(self.routes) >= CAPACITY:
            return "capacity"
        with self.controller.stores.open(policy, write=True) as conn:
            if not policy.current() or not inbox.current(conn, event):
                return "cancelled"
            conn.execute("DELETE FROM group_cooldowns WHERE until<=?", (now,))
            thread = bookmarks.thread_id(conn, event)
            if not signal.direct and _cooldown(conn, key, "thread", thread) > now:
                return "silence_pause"
            waiting = conn.execute("""
                SELECT min(ready) FROM group_notices WHERE chat_id=? AND topic_id=?
                AND shown IS NULL AND recovering=0 AND expires>? AND policy_version=?
            """, (*key.ids, now, policy.version)).fetchone()[0]
            ready = min(waiting, now + MERGE) if waiting is not None else now + MERGE
            row_id = uuid.uuid4().hex
            inserted = conn.execute("""
                INSERT OR IGNORE INTO group_notices
                (id,chat_id,topic_id,seq,message_id,version,policy_version,reason,thread,ready,expires,shown,trace)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL,?)
            """, (row_id, *key.ids, event.seq, event.message_id, event.version,
                  policy.version, signal.reason, thread, ready, expires, audit.trace(signal))).rowcount
            if not inserted:
                return "duplicate"
            # Preserve direct questions first. Bound the number of sources in a merged notice.
            excess = conn.execute("""
                SELECT id FROM group_notices WHERE chat_id=? AND topic_id=? AND shown IS NULL
                ORDER BY (reason IN ('mention','reply_to_self')) DESC,seq DESC LIMIT -1 OFFSET ?
            """, (*key.ids, MAX_REASONS)).fetchall()
            for old, in excess:
                _drop(conn, old)
            if any(old == row_id for old, in excess):
                return "capacity"
            inbox.hold(conn, [event], row_id, expires, priority=2)
        self.routes[key] = (policy, signal.route)
        self.changed.set()
        return "merged" if waiting is not None else "queued"

    def _ready(self, key, policy, route, now):
        result = []
        discarded = []
        waiting = False
        if not policy.current() or policy.muted:
            self.routes.pop(key, None)
            return result
        with self.controller.stores.open(policy, write=True) as conn:
            rows = conn.execute("""
                SELECT * FROM group_notices WHERE chat_id=? AND topic_id=? AND shown IS NULL
                AND recovering=0 ORDER BY seq
            """, key.ids).fetchall()
            for row in rows:
                event = inbox.message(conn, key, row["message_id"])
                if (not event or event.seq != row["seq"] or row["policy_version"] != policy.version
                        or row["expires"] <= now):
                    _drop(conn, row["id"])
                    if event:
                        discarded.append((Signal(policy, route, event, row["reason"]),
                                          "expired" if row["expires"] <= now else "cancelled"))
                    continue
                signal = Signal(policy, route, event, row["reason"])
                if row["ready"] > now:
                    waiting = True
                    continue
                if signal.direct and _cooldown(conn, key, "author", event.author_id) > now:
                    waiting = True
                    continue
                if not signal.direct and _cooldown(conn, key, "thread", row["thread"]) > now:
                    _drop(conn, row["id"])
                    discarded.append((signal, "silence_pause"))
                    continue
                if not signal.valid(self.controller):
                    _drop(conn, row["id"])
                    discarded.append((signal, "cancelled"))
                    continue
                result.append((row, signal))
        for signal, reason in discarded:
            self.controller.record(signal, "notification", reason)
        if not waiting and not result:
            self.routes.pop(key, None)
        return result

    def take(self, *, busy: bool = False) -> Notice | None:
        """Reserve just the currently visible sources, before calling the main model."""
        now = self.clock()
        candidates = []
        for key, (policy, route) in list(self.routes.items()):
            ready = self._ready(key, policy, route, now)
            if not ready:
                continue
            direct = any(s.direct for _, s in ready)
            if busy and not direct and now - ready[0][1].event.received < 15:
                continue
            rank = (not direct, key.chat_id == self._last_chat, ready[0][1].event.received)
            candidates.append((rank, key, policy, ready))
        if not candidates:
            return None
        _, key, policy, ready = min(candidates, key=lambda x: x[0])
        token = uuid.uuid4().hex
        with self.controller.stores.open(policy, write=True) as conn:
            if not policy.current():
                return None
            for row, signal in ready:
                conn.execute("UPDATE group_notices SET shown=? WHERE id=?", (token, row["id"]))
                if signal.direct:
                    _pause(conn, key, "author", signal.event.author_id, now + AUTHOR_PAUSE)
        self._last_chat = key.chat_id
        self.routes.move_to_end(key)
        return Notice(token, tuple(s for _, s in ready), focus_snapshot(), min(r["expires"] for r, _ in ready))

    def finish(self, notice: Notice, outcome: str):
        """Settle a token or release it if an unrelated focus change won the race."""
        policy = notice.primary.policy
        if not policy.current():
            return
        now = self.clock()
        with self.controller.stores.open(policy, write=True) as conn:
            for row in conn.execute("SELECT * FROM group_notices WHERE shown=?", (notice.token,)).fetchall():
                if outcome == "requeue" and row["expires"] > now:
                    conn.execute("UPDATE group_notices SET shown=NULL WHERE id=?", (row["id"],))
                    continue
                if outcome == "silence":
                    _pause(conn, notice.key, "thread", row["thread"], now + SILENCE_PAUSE)
                _drop(conn, row["id"])
        self.changed.set()
