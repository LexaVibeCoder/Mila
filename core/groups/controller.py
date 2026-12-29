"""Account-level boundary between TDLib updates and the group decision pipeline."""

from __future__ import annotations

import asyncio
import logging
from weakref import WeakValueDictionary
from contextlib import closing
from dataclasses import dataclass, replace
from time import time

from pytdbot import types as td

from core import db
from core.chat_activity import chat_activity
from core.events import ConversationKey, GroupEvent, GroupRoute
from core.groups import (archive, attention, audit, bookmarks, budget, community, dialog, dispatch,
                         focus, forgetting, freshness, inbox, indexing, invalidation, media_worker, members,
                         morning, roster, summaries)
from core.groups.normalize import identify, normalize, provisional_key, with_content
from core.groups.notices import Notices
from core.groups.policy import Policy, admit_discovered, discovery_version, policy_for
from core.groups.queue import DecisionQueue
from core.groups.schema import bind_route
from core.groups.store import Stores
from core.tg_adapter import get_chat, group_route

log = logging.getLogger(__name__)


@dataclass
class _Pending:
    event: GroupEvent


class GroupController:
    """Keep admission ordered per group, independently of private workers and LLMs."""

    def __init__(self, bot):
        self.bot = bot
        self.stores = Stores()
        self.decisions = DecisionQueue(self)
        self.notices = Notices(self)
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._pending: dict[tuple[str, str], _Pending] = {}
        self._tasks: set[asyncio.Task] = set()
        self.stopped = False
        self.focus_changed = asyncio.Event()
        self.dialog = dialog.Dialog(self)
        self.model_lock = asyncio.Lock()
        self.typing = freshness.Typing()
        self.media_ready = asyncio.Event()

    def start(self, recovered=()):
        """Begin bounded background work once the Telegram account is known."""
        if recovered:
            from core.groups import recovery
            self.spawn(recovery.restore(self, recovered))
        self.spawn(roster.run(self))
        self.spawn(dispatch.run(self))
        self.spawn(self.dialog.run())
        self.spawn(focus.monitor(self))
        self.spawn(summaries.run(self))
        self.spawn(indexing.run(self))
        self.spawn(media_worker.run(self))
        self.spawn(morning.run(self))
        self.spawn(invalidation.run(self))

    def reconcile(self):
        """Release obsolete in-process work. The version check at each effect is immediate."""
        queue = self.decisions
        routes = self.notices.routes
        now = time()
        with closing(db.get_conn()) as conn, conn:
            queue.discard_stale(conn)
            self.stores.discard_stale(conn)
            self.stores.prune(now)
            for key, (policy, _) in list(routes.items()):
                if not policy.current(conn=conn):
                    del routes[key]
            keys = set(routes) | set(queue.queues) | set(queue.running)
            if not keys and not conn.execute("SELECT 1 FROM group_queue_depth LIMIT 1").fetchone():
                return
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM group_queue_depth")
            for key in keys:
                policy = policy_for(key, conn=conn)
                if not policy or policy.muted:
                    continue
                simulated = 0
                if policy.mode == "shadow" and key in routes:
                    with self.stores.open(policy) as temp:
                        simulated = temp.execute("SELECT count(*) FROM group_notices WHERE chat_id=? "
                                                 "AND topic_id=? AND shown IS NULL AND expires>?",
                                                 (*key.ids, now)).fetchone()[0]
                running = queue.inflight.get(key)
                conn.execute("INSERT INTO group_queue_depth VALUES(?,?,?,?,?,?,?)", (
                    *key.ids, policy.version, now,
                    sum(job.signal.policy == policy for job in queue.queues.get(key, ())),
                    int(running is not None and running.signal.policy == policy), simulated))

    async def enter(self, notice, *, note=""):
        """A focus transition needs a validated, current notification."""
        route = await roster.resolve_route(self.bot.app, notice.key)
        if (not route or route.telegram_group_id != notice.primary.route.telegram_group_id
                or route.kind != notice.primary.route.kind):
            if route is None and notice.primary.policy.active and notice.valid(self):
                from core.action_journal import record_activity_async
                await record_activity_async('open_failed',notice.key.chat_id,topic_id=notice.key.topic_id,activity_generation=notice.focus[-1])
            return "access_denied"
        visit = focus.enter(self, notice)
        if not visit:
            return "cancelled"
        self.dialog.remember_entry(visit, note)
        self.focus_changed.set()
        await self._read_preview(notice, visit)
        return "enter_dialog"

    async def enter_selected(self, choice, expected, revisions, *, from_private=False, guard=lambda: True, note=""):
        """Called only under the existing account turn lock, from rest or a private focus."""
        from core.groups.queue import focus_snapshot
        from core.groups.selection import tools
        if (self.stopped or not self.bot.messages.turn_lock.locked() or not attention.awake() or not guard()
                or focus_snapshot() != expected or not tools({choice.alias:[choice]})
                or dict(self.bot.messages._revisions) != revisions or not choice.policy.current()):
            return None
        try:
            async with asyncio.timeout(8):
                route = await roster.resolve_route(self.bot.app, choice.policy.key)
        except TimeoutError:
            route=None
        if (dict(self.bot.messages._revisions) != revisions or not tools({choice.alias:[choice]}) or not guard()):
            return None
        if route is None:
            if choice.policy.current() and focus_snapshot()==expected and not self.stopped:
                from core.action_journal import record_activity_async
                await record_activity_async('open_failed',choice.policy.key.chat_id,topic_id=choice.policy.key.topic_id,activity_generation=expected[-1])
            return None
        visit = focus.enter_selected(self,choice,route,expected,from_private=from_private)
        if visit:
            self.dialog.remember_entry(visit, note)
            self.focus_changed.set()
        return visit

    async def brush_off(self, notice, args):
        """A one-off note must only go through the group gateway."""
        from core.delivery import deliver_group, plan_brush_off
        plan = plan_brush_off(self, notice, args)
        if not plan:
            return "grant_denied"
        outcome = await deliver_group(self, plan)
        # A pending TDLib message has a real temporary ID; unknown is not acceptance.
        if outcome in ("pending", "confirmed"):
            await self._read_preview(notice)
        return outcome

    async def _read_preview(self, notice, visit=None):
        """Acknowledge only lines shown on entry or an accepted one-off answer."""
        from core.groups import audience
        from core.groups.queue import focus_snapshot
        from core.tg_adapter import mark_group_read

        policy = notice.primary.policy
        if not notice.displayed or not policy.active:
            return

        def current():
            if self.stopped or not attention.awake():
                return False
            if visit is None:
                return focus_snapshot() == notice.focus and notice.valid(self)
            # Entry consumes the notification, so its original token is no longer valid.
            with closing(db.get_conn()) as conn:
                return visit.current(conn) and all(
                    audience.permits_original(conn, policy, event) for event in notice.displayed)

        published = await mark_group_read(self.bot.app, notice.key, notice.displayed, current=current,activity_generation=visit.generation if visit else notice.focus[-1],verify_empty=visit is not None)
        self.record(notice.primary, "read", "published" if published else "internal", turn_id=notice.token)

    def member_update(self, client, update):
        """Ignore private, unconfigured and shadow membership updates."""
        if self.stopped or not getattr(self.bot.me, "id", None):
            return
        for key in roster.configured_chats():
            if key.chat_id == str(update.chat_id) and (policy := policy_for(key)):
                self.spawn(roster.update_member(client, policy, update.new_chat_member, str(self.bot.me.id)))
                break

    def spawn(self, coro):
        """Own background tasks and report only failure classes, never update data."""
        if self.stopped:
            coro.close()
            return None
        task = asyncio.create_task(coro)
        self._tasks.add(task)

        def finished(done):
            self._tasks.discard(done)
            if not done.cancelled() and (exc := done.exception()) is not None:
                log.error("Group worker failed (%s)", type(exc).__name__)

        task.add_done_callback(finished)
        return task

    async def close(self):
        """Revoke pending admissions before cancelling workers."""
        self.stopped = True
        self._pending.clear()
        self.decisions.discard()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.stores.close()

    async def resolve(self, client, message):
        """Return a private chat to the legacy path, or consume an approved group update."""
        key = provisional_key(message)
        policy = policy_for(key) if key else None
        discovery = None
        if (key and not policy and message.chat_id < 0 and not message.is_outgoing
                and not getattr(message, "is_channel_post", False) and getattr(self.bot.me, "id", None)):
            discovery = discovery_version(key, message.date)
        if (not policy and not discovery) or not getattr(self.bot.me, "id", None):
            return await get_chat(client, message.chat_id)
        identity = key.chat_id, str(message.id)
        event = normalize(key, message, str(self.bot.me.id))
        previous = self._pending.get(identity)
        if previous and event.version <= previous.event.version:
            return None
        if self.stopped or len(self._pending) >= 2000:
            return None
        # Reserve synchronously before getChat/getUser so an intervening deletion wins.
        claim = self._pending[identity] = _Pending(event)
        try:
            async with self._locks.setdefault(key.chat_id, asyncio.Lock()):
                if self._pending.get(identity) is not claim or (policy and not policy.current()):
                    return None
                chat = await get_chat(client, message.chat_id)
                if isinstance(getattr(chat, "type", None), td.ChatTypePrivate):
                    return chat
                if self._pending.get(identity) is not claim or (policy and not policy.current()):
                    return None
                route = await group_route(client, chat, message)
                if not route or route.key != key or self._pending.get(identity) is not claim:
                    return None
                async with chat_activity(key.chat_id):
                    if self._pending.get(identity) is not claim or self.stopped:
                        return None
                    if not policy and discovery:
                        policy = admit_discovered(route, claim.event.message_id, discovery)
                    if not policy or message.id < policy.first_message or not policy.current():
                        return None
                    registered = self._register(policy, route, claim.event)
                    self._pending.pop(identity)
            if registered:
                await self._finish(client, policy, route, registered)
                if registered.service and policy.mode == "active" and policy.current():
                    self.spawn(roster.service_members(client, policy, message.content,
                                                      registered.author_id, str(self.bot.me.id)))
        except Exception as exc:
            log.error("Group admission failed (%s)", type(exc).__name__)
        finally:
            if self._pending.get(identity) is claim:
                self._pending.pop(identity, None)
        return None

    def _register(self, policy, route, event):
        with self.stores.open(policy, write=True) as conn:
            if not policy.current():
                return None
            if policy.mode == "active":
                bind_route(conn, route)
                if route.protected_content:
                    media_worker.revoke_stored(conn, route.key.chat_id)
                if conn.execute(
                        "SELECT 1 FROM group_message_meta WHERE chat_id=? AND message_id=? AND version>=?",
                        (event.key.chat_id, *event.ref)).fetchone():
                    return None
            else:
                with closing(db.get_conn()) as live:
                    if not forgetting.permitted(live, event):
                        return None
            if event.parent_id:
                parent = inbox.message(conn, event.key, event.parent_id)
                if parent:
                    if parent.author_kind in ("user", "self", "bot"):
                        event = replace(event, parent_author=parent.author_id)
            return inbox.accept(conn, event)

    async def _finish(self, client, policy: Policy, route: GroupRoute, event: GroupEvent):
        with self.stores.open(policy) as conn:
            session = morning.sleeping(conn) if policy.active else None
        event = await identify(client, event)
        if self.stopped or not policy.current():
            return
        stopped = False
        with self.stores.open(policy, write=True) as conn:
            if not policy.current() or not inbox.enrich(conn, event):
                return
            if policy.mode == "active":
                members.observe_sender(conn, event)
                stopped = policy.active and community.observe(conn, event, self.bot.me)
                session = session or morning.sleeping(conn)
                if not stopped and not route.protected_content and media_worker.enqueue(conn, policy, event):
                    self.media_ready.set()
                if session and not stopped:
                    morning.remember(conn, session, policy, event, self.bot.me)
                elif event.outgoing and event.author_kind == "self":
                    archive.save(conn, event, self.bot.me)
        signal = attention.Signal(policy, route, event, "incoming")
        self.record(signal, "event", "own" if event.outgoing else "service" if event.service else "incoming")
        if stopped:
            self.focus_changed.set()
            self.record(signal, "route", "boundary")
            return
        if session:
            self.record(signal, "route", "sleep")
            return
        if not policy.muted and event.candidate:
            await self.on_candidate(policy, route, event)
        else:
            self.record(signal, "route", "muted" if policy.muted else "excluded")

    async def on_candidate(self, policy: Policy, route: GroupRoute, event: GroupEvent):
        """Entry point for attention after admission, independent of the private queue."""

        if self.dialog.receives(policy, route, event):
            return
        signal = await attention.classify(self, policy, route, event)
        if self.dialog.receives(policy, route, event):
            return
        if not signal or not signal.valid(self):
            reason = "sleep" if not attention.awake() else "blocked" if attention.blocked(event.author_id) else "cancelled"
            self.record(attention.Signal(policy, route, event, reason), "route", reason)
            return
        self.record(signal, "route", signal.reason)
        with self.stores.open(policy, write=True) as conn:
            bookmarks.extend(conn, signal.event)
        if signal.direct:
            self.notify(signal)
        else:
            self.background(signal)

    def notify(self, signal: attention.Signal):
        """Submit a verified invitation to the account queue."""
        self.record(signal, "notification", self.notices.enqueue(signal))

    def background(self, signal: attention.Signal):
        """Submit a non-addressed message for a background decision."""

        self.decisions.submit(signal)

    async def decide(self, signal: attention.Signal, state: dict) -> str:
        """Send a single, metered decision without a fallback model."""
        return await budget.evaluate(signal, state)

    def record(self, signal: attention.Signal, stage: str, reason: str, *, turn_id: str | None = None):
        """Receive a structured outcome without producing a transcript."""
        audit.record(signal, stage, reason, turn_id=turn_id)

    def _existing(self, chat: str, mid: str, *, include_parent: bool = False):
        for shadow in (False, True):
            if shadow and chat not in self.stores.shadow:
                continue
            with closing(db.get_conn()) as live:
                conn = self.stores.shadow[chat][1] if shadow else live
                row = conn.execute("SELECT topic_id FROM group_inbox WHERE chat_id=? AND message_id=?",
                                   (chat, mid)).fetchone()
                if not row and not shadow:
                    row = conn.execute("SELECT topic_id FROM group_message_meta WHERE chat_id=? AND message_id=?",
                                       (chat, mid)).fetchone()
                if not row and include_parent:
                    row = conn.execute("SELECT topic_id FROM group_inbox WHERE chat_id=? AND parent_id=?",
                                       (chat, mid)).fetchone()
            if row:
                policy = policy_for(ConversationKey(chat, row[0]))
                if policy and (policy.mode == "shadow") == shadow:
                    return policy
        return None

    def delete(self, update):
        """Ignore local cache eviction. Permanent deletions carry no topic."""
        if self.stopped or update.from_cache or not update.is_permanent:
            return
        chat = str(update.chat_id)
        for message_id in update.message_ids or []:
            mid = str(message_id)
            pending = self._pending.pop((chat, mid), None)
            policy = policy_for(pending.event.key) if pending else self._existing(chat, mid, include_parent=True)
            if policy:
                with self.stores.open(policy, write=True) as conn:
                    if policy.current():
                        inbox.remove(conn, chat, mid)
                        bookmarks.prune(conn)
            if not policy or policy.mode == "shadow":
                self._retire_known(chat, mid)
            # A confirmed outbox/read fact can outlive the archived original.
            # Permanent deletion still revokes that known fact, no lookup or read.
            from core.action_journal import revoke_group_source
            with closing(db.get_conn()) as conn, conn:
                revoke_group_source(conn,chat,mid)

    def _retire_known(self, chat, mid):
        """Redact known history even after an inbox entry expires or a group is stopped."""
        with closing(db.get_conn()) as conn, conn:
            if invalidation.known(conn, chat, mid) or conn.execute(
                    "SELECT 1 FROM group_inbox WHERE chat_id=? AND message_id=?", (chat, mid)).fetchone():
                conn.execute("BEGIN IMMEDIATE")
                inbox.remove(conn, chat, mid)
                bookmarks.prune(conn)

    def edit(self, update):
        """Apply TDLib content changes without generating a second invitation."""
        if self.stopped:
            return
        chat, mid = str(update.chat_id), str(update.message_id)
        pending = self._pending.get((chat, mid))
        policy = policy_for(pending.event.key) if pending else self._existing(chat, mid)
        if not policy or policy.mode == "shadow":
            self._retire_known(chat, mid)
        if not policy:
            # Until membership is verified there is no persisted group to edit. Drop the
            # pending admission rather than recording its superseded text after getChat.
            if pending:
                self._pending.pop((chat, mid), None)
            return
        with self.stores.open(policy, write=True) as conn:
            if not policy.current():
                return
            original = inbox.message(conn, policy.key, mid)
            if not original and not pending and policy.mode == "active":
                original = invalidation.archived(conn, policy.key, mid)
            if not original and not pending:
                if policy.mode == "active" and invalidation.known(conn, chat, mid):
                    invalidation.revoke(conn, chat, mid)
                return
            event = original or pending.event
            updated = with_content(event, update.new_content)
            if updated == event:
                return
            updated = replace(updated, version=max(event.version + 1, int(time())))
            if original:
                saved = inbox.accept(conn, updated)
                if saved and original.seq > 0 and media_worker.enqueue(conn, policy, saved):
                    self.media_ready.set()
                self.focus_changed.set()
            else:
                pending.event = updated
