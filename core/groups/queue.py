"""A bounded, non-blocking round-robin scheduler for background decisions."""

from __future__ import annotations

import asyncio
import time
from collections import Counter, OrderedDict, deque
from contextlib import closing
from dataclasses import dataclass, replace

from core import db
from core.events import ConversationKey, GroupEvent
from core.groups import bookmarks, inbox, liquid
from core.groups.attention import Signal

MAX_WAIT = 10
MAX_CONCURRENT = 2
MAX_PER_TOPIC = 64
MAX_PENDING = 256
ALBUM_QUIET = 0.8


def focus_snapshot() -> tuple:
    """Observe the account without writing presence during shadow evaluation."""
    with closing(db.get_conn()) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='presence_state'").fetchone():
            return None, None, 0
        row = conn.execute("SELECT * FROM presence_state WHERE id=1").fetchone()
        data = dict(row) if row else {}
        return (data.get("focus_chat_id"), data.get("focus_topic_id"),
                data.get("generation", data.get("updated_at") or 0))


@dataclass(slots=True)
class Job:
    signal: Signal
    focus: tuple
    ready: float
    parts: tuple[GroupEvent, ...]
    thread: str

    @property
    def key(self):
        return self.signal.event.key

    @property
    def album(self):
        event = self.signal.event
        return (event.author_id, event.album_id) if event.album_id else None


class DecisionQueue:
    """A network request never owns a transaction or the account turn lock."""

    def __init__(self, controller, *, clock=time.time):
        self.controller = controller
        self.clock = clock
        self.queues: OrderedDict[ConversationKey, deque[Job]] = OrderedDict()
        self.running: dict[ConversationKey, asyncio.Task] = {}
        self.inflight: dict[ConversationKey, Job] = {}
        self.outcomes = Counter()
        self._wake: asyncio.TimerHandle | None = None

    def _record(self, job: Job, reason: str):
        self.outcomes[reason] += 1
        self.controller.record(job.signal, "liquid", reason)

    def submit(self, signal: Signal):
        """Queue at most one decision per album from the same participant."""
        event, now = signal.event, self.clock()
        with self.controller.stores.open(signal.policy) as conn:
            thread = bookmarks.thread_id(conn, event)
        focus = focus_snapshot()
        job = Job(signal, focus, now + (ALBUM_QUIET if event.album_id else 0), (event,), thread)
        queue = self.queues.setdefault(job.key, deque())
        if job.album:
            for current in reversed(queue):
                if (current.album == job.album and current.focus == job.focus
                        and current.signal.policy == signal.policy and len(current.parts) < 10):
                    current.parts = tuple(sorted((*current.parts, event), key=lambda r: r.seq))
                    current.signal = replace(signal, event=current.parts[-1])
                    current.ready = min(current.parts[0].received + 3, job.ready)
                    self._record(job, "album")
                    self.pump()
                    return
        if len(queue) >= MAX_PER_TOPIC or (queue and now - queue[0].signal.event.received > MAX_WAIT):
            seen = set()
            keep = deque()
            for item in reversed(queue):
                if now - item.signal.event.received > MAX_WAIT:
                    self._record(item, "expired")
                elif item.thread in seen:
                    self._record(item, "coalesced")
                else:
                    keep.appendleft(item)
                    seen.add(item.thread)
            queue = self.queues[job.key] = keep
        if len(queue) >= MAX_PER_TOPIC:
            self._record(queue.popleft(), "capacity")
        if sum(map(len, self.queues.values())) >= MAX_PENDING:
            largest = max(self.queues, key=lambda k: len(self.queues[k]))
            self._record(self.queues[largest].popleft(), "capacity")
            if not self.queues[largest] and largest != job.key:
                del self.queues[largest]
        queue.append(job)
        self.pump()

    def pump(self):
        """Dispatch ready jobs in rotation, skipping conversations already running."""
        if self._wake:
            self._wake.cancel()
            self._wake = None
        if self.controller.stopped:
            return
        delay = None
        for key in list(self.queues):
            if len(self.running) >= MAX_CONCURRENT:
                break
            if key in self.running:
                continue
            queue = self.queues[key]
            while queue and self.clock() - queue[0].signal.event.received > MAX_WAIT:
                self._record(queue.popleft(), "expired")
            if not queue:
                del self.queues[key]
                continue
            wait = queue[0].ready - self.clock()
            if wait > 0:
                delay = wait if delay is None else min(delay, wait)
                continue
            job = queue.popleft()
            if queue:
                self.queues.move_to_end(key)
            else:
                del self.queues[key]
            task = self.controller.spawn(self._execute(job))
            self.running[key] = task
            self.inflight[key] = job
            task.add_done_callback(lambda _, k=key: self._finished(k))
        if delay is not None:
            self._wake = asyncio.get_running_loop().call_later(delay, self.pump)

    def _finished(self, key):
        self.inflight.pop(key, None)
        self.running.pop(key, None)
        if key in self.queues:
            self.queues.move_to_end(key)
        self.pump()

    def _valid(self, job):
        if self.clock() - job.signal.event.received > MAX_WAIT:
            return "expired"
        if not job.signal.valid(self.controller):
            return "cancelled"
        current = focus_snapshot()
        if job.signal.policy.mode == "active" and (current != job.focus or current[:2] == job.key.ids):
            return "focus_changed"
        with self.controller.stores.open(job.signal.policy) as conn:
            if not all(inbox.current(conn, e) for e in job.parts):
                return "cancelled"
        return None

    async def _execute(self, job):
        signal, event = job.signal, job.signal.event
        if reason := self._valid(job):
            self._record(job, reason)
            return
        try:
            with self.controller.stores.open(signal.policy) as conn:
                anchors = bookmarks.anchors(conn, job.parts[0], now=self.clock())
                state = liquid.build_state(conn, signal, self.controller.bot.me,
                                           anchors=anchors, album=job.parts)
            choice = await self.controller.decide(signal, state)
            if reason := self._valid(job):
                self._record(job, reason)
                return
            if choice == "look":
                with self.controller.stores.open(signal.policy, write=True) as conn:
                    if signal.policy.current() and inbox.current(conn, event):
                        bookmarks.mark(conn, event, now=self.clock())
            self._record(job, choice)
            if choice == "reply":
                if state.get("initiative") and state.get("relationships", {}).get("group") == "close_circle":
                    self.controller.record(signal, "community", "close_circle")
                self.controller.notify(replace(signal, reason="liquid"))
        except asyncio.CancelledError:
            self._record(job, "cancelled")
            raise
        except Exception:
            self._record(job, "error")

    def discard_stale(self, conn):
        """Release obsolete work without cancelling new jobs for a re-enabled topic."""
        for key, jobs in list(self.queues.items()):
            kept = deque()
            for job in jobs:
                if job.signal.policy.current(conn=conn):
                    kept.append(job)
                else:
                    self._record(job, "cancelled")
            if kept:
                self.queues[key] = kept
            else:
                self.queues.pop(key)
        for key, job in self.inflight.items():
            if not job.signal.policy.current(conn=conn):
                self.running[key].cancel()

    def discard(self, chat: str | None = None):
        """Stop a group or the entire queue, including delayed albums."""
        for key in list(self.queues):
            if chat is None or chat == key.chat_id:
                for job in self.queues.pop(key):
                    self._record(job, "cancelled")
        for key, task in self.running.items():
            if chat is None or chat == key.chat_id:
                task.cancel()
        if self._wake and not self.queues:
            self._wake.cancel()
            self._wake = None
