"""One direct reader for the active visit, with bounded batching and a success cursor."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import logging
import time
import uuid
from contextlib import closing

from core import db, delivery
from core.groups import archive, attention, audience, audit, budget, community, context, focus, inbox, recall, roster, turns
from core.groups.tokens import count, encoded
from core.llm.persona import load_prompt
from core.llm.turn_memory import context_limit, message_cost
from core.tools.executor import group_reply_tools, group_search_tools, group_visit_tools, single_action
from core.needs.tracker import get_tracker

log = logging.getLogger(__name__)

QUIET = 1.5
MAX_WAIT = 6
BATCH = 12
BACKLOG = 36


def install(conn):
    """Keep the per-version display receipt separate from Telegram's read marker."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_seen (
            chat_id TEXT NOT NULL, topic_id TEXT NOT NULL, message_id TEXT NOT NULL,
            version INTEGER NOT NULL, seq INTEGER NOT NULL, generation INTEGER NOT NULL,
            shown REAL NOT NULL, PRIMARY KEY(chat_id, message_id, version)
        );
        CREATE INDEX IF NOT EXISTS idx_seen_key ON group_seen(chat_id,topic_id,seq);
    """)


def pending(conn, visit):
    """Arrival order drives batching. Telegram order is restored only for display."""
    rows = inbox.timeline(conn, visit.key, after=visit.seen_seq)
    return sorted((e for e in rows if audience.permits_original(conn, visit.policy, e)), key=lambda e: e.seq)


def schedule(visit, events, me, now) -> tuple[float | None, int]:
    """Return seconds to wait and an immutable upper bound for the next turn."""
    if visit.initial:
        return 0, visit.entry_seq
    speakers = [e for e in events if e.candidate]
    if not speakers:
        return None, visit.seen_seq
    if len(events) >= BATCH:
        return 0, events[-1].seq
    quiet = .25 if any(context._direct(e, me) for e in speakers) else QUIET
    due = min(speakers[-1].received + quiet, speakers[0].received + MAX_WAIT)
    return max(0, due-now), events[-1].seq


def commit_read(conn, data: context.GroupContext, now, me) -> bool:
    """The displayed set and its frontier are committed together, even for silence."""
    if not data.valid(conn) or not attention.awake():
        return False
    won = conn.execute("""
        UPDATE group_visits SET seen_seq=?,initial_done=1
        WHERE generation=? AND seen_seq=? AND initial_done=? AND ended IS NULL
    """, (data.through, data.visit.generation, data.visit.seen_seq, int(data.visit.initial_done))).rowcount
    if not won:
        return False
    conn.executemany("INSERT OR IGNORE INTO group_seen VALUES(?,?,?,?,?,?,?)", (
        (*e.key.ids, *e.ref, e.seq, data.visit.generation, now) for e in data.seen))
    for event in data.seen:
        archive.save(conn, event, me, generation=data.visit.generation, now=now)
    inbox.release(conn, data.visit.owner)
    return True


class Dialog:
    """A later arrival never cancels a whole turn just because another person spoke."""

    def __init__(self, controller, clock=time.time):
        self.controller = controller
        self.clock = clock
        self.retry_at = 0
        self.generation = None
        self.recall = recall.Recall()
        self._entry_note = None

    def remember_entry(self, visit, note: str):
        """Bind one reminder to the exact topic and generation, outside shared presence."""
        self._entry_note = (visit.snapshot, note.strip()) if note.strip() else None

    def entry_note(self, visit) -> str:
        """Keep the reminder across rebuilds of the initial turn only."""
        if visit.initial and self._entry_note and self._entry_note[0] == visit.snapshot:
            return self._entry_note[1]
        return ""

    def receives(self, policy, route, event):
        """Bypass Liquid entirely, including the race with a delayed parent lookup."""
        if not policy.active:
            return False
        visit = focus.active()
        if not visit or visit.policy != policy:
            return False
        if (event.seq > visit.entry_seq and event.candidate and not event.forwarded
                and visit.started <= event.received < focus.idle_deadline(visit)
                and any(not token.startswith("@") for token in event.text.split())
                and attention.awake()):
            with closing(db.get_conn()) as conn, conn:
                if (audience.permits_original(conn, policy, event)
                        and (context._direct(event, self.controller.bot.me)
                             or community.effective(conn, policy)[1])):
                    focus.contact(conn, visit.generation, event.received)
        signal = attention.Signal(policy, route, event, "focused")
        self.controller.record(signal, "route", "focused")
        self.controller.focus_changed.set()
        return True

    def tools(self, data=None, *, review=False):
        """Only explicit group tools may be offered in this turn."""
        # No direct reply to an old line on an independent entry. New arrivals can be replied to normally.
        labels = (data.labels if data.visit.anchor_id or not data.visit.initial else
                  {ref:event for ref,event in data.labels.items() if event in data.new}) if data else {}
        speech = group_reply_tools(labels)
        search = group_search_tools() if data and not review else []
        return [*speech, *group_visit_tools(review=review), *search]

    async def generate(self, data, *, review=False, prelude=None):
        """Fresh model request per batch. A provider failure never counts as silence."""
        tools = self.tools(data, review=review)

        messages = list(data.messages)
        if review:
            messages.append({"role": "user", "content": load_prompt("groups/review")})

        async def request(usage):
            return await turns.complete(data.visit.policy, data.attempts, messages, tools, usage, limit=1024, activity_base=data.activity_base,activity_grants=data.grants)

        async def choose(answer):
            choice, args = single_action(answer, tools)
            if choice not in {t['function']['name'] for t in tools}:
                return choice, args
            text = (answer.get('content') or '').strip()
            # Identical companion + native reply is one speech act, addressed
            # to the proper parent by the original reply tool.
            if not text or choice == 'reply_in_group' and text == args.get('text','').strip():
                return choice, args
            if prelude is None or not await prelude(text, choice, args):
                return 'prelude_failed', {}
            messages.append({'role':'assistant','content':text})
            messages.append({'role':'system','content':'Предыдущий текст уже отправлен. Не повторяй его.'})
            return choice, args

        queued = self.clock() - min((e.received for e in data.new), default=self.clock())
        message = await budget.call(data.visit.policy, "main", request, queued=queued)
        choice, args = await choose(message)
        if choice == "search_memory":
            if not group_search_tools() or not data.visit.current():
                return "forbidden_tool", {}
            tools = [t for t in tools if t["function"]["name"] != "search_memory"]
            hits = await self.recall.find(audience.Audience(data.visit.policy), args["source"], args["query"])
            def recall_packet():
                return {"role": "user", "content": encoded({"recall": [row for _, _, row in hits]})}
            def fits(extra):
                return (sum(message_cost(m) for m in messages) + message_cost(extra)
                        + count(encoded(tools)) + 1400 <= context_limit())
            while hits and not fits(recall_packet()):
                hits.pop()
            packet = recall_packet()
            if not fits(packet):
                return "overload", {}
            data.lookups.extend((kind, key) for kind, key, _ in hits)
            with closing(db.get_conn()) as conn:
                if not data.valid(conn) or not group_search_tools():
                    return "cancelled", {}
            messages.append(packet)
            if hits:
                from core.action_journal import record_activity_async
                await record_activity_async('search_memory',data.visit.key.chat_id,topic_id=data.visit.key.topic_id,activity_generation=data.visit.generation)
                with closing(db.get_conn()) as conn:
                    if not data.valid(conn) or not group_search_tools():
                        return 'cancelled',{}
            answer = await budget.call(data.visit.policy, "main", request)
            choice, args = await choose(answer)
        if choice == "unknown_ref":
            with closing(db.get_conn()) as conn:
                if not data.valid(conn):
                    return "cancelled", {}
            tools = group_reply_tools(data.labels)
            if not tools:
                return "forbidden_tool", {}
            repair = {"role": "user", "content": load_prompt("groups/refresh")}
            if (sum(message_cost(m) for m in messages) + message_cost(repair)
                    + count(encoded(tools)) + 1400 > context_limit()):
                return "overload", {}
            messages.append(repair)
            retry = await budget.call(data.visit.policy, "main", request)
            choice, args = await choose(retry)
            if choice == 'prelude_failed':
                return choice, args
            if choice != "reply_in_group":
                return "unknown_ref", {}
        return choice, args

    async def _read(self, data, route, args, turn_id):
        """Commit a display once, before its first confirmed speech act."""
        with closing(db.get_conn()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if not commit_read(conn, data, self.clock(), self.controller.bot.me):
                parent = data.labels.get(args.get("message_ref"))
                if parent and not inbox.message(conn, parent.key, parent.message_id):
                    return "cancelled"
                return "rebuild" if data.visit.current(conn) else "cancelled"
        get_tracker().group_activity(spoke=False)
        if data.visit.initial and not data.visit.anchor_id and not data.new:
            from core.action_journal import record_activity_async
            await record_activity_async('empty_check',data.visit.key.chat_id,topic_id=data.visit.key.topic_id,activity_generation=data.visit.generation,empty_reason='available')
        published = await self.controller.bot.mark_group_read(data)
        for event in data.new:
            self.controller.record(attention.Signal(data.visit.policy, route, event, "focused"),
                                   "read", "published" if published else "internal", turn_id=turn_id)
        return None

    async def apply(self, data, route, choice, args, *, turn_id, review, read_committed=False, prior_turn_ids=()):
        """Commit a successful display before acting on the resulting choice."""
        if not read_committed:
            if refused := await self._read(data, route, args, turn_id):
                return refused
        with closing(db.get_conn()) as conn:
            if not data.valid(conn) or not attention.awake():
                return "cancelled"
        permitted = {t["function"]["name"] for t in group_visit_tools(review=review)}
        if choice in ("mute_chat", "enter_rest", "stay_in_group") and choice not in permitted:
            choice = "forbidden_tool"
        if choice == "mute_chat":
            from core.groups.policy import configure_group
            policy = data.visit.policy
            options = policy.options.model_copy(update={"mute_until": time.time() + 60 * args["duration_minutes"]})
            configure_group(policy.key.chat_id, options, expected_version=int(policy.version.split(":")[-1]))
            self.controller.decisions.discard(policy.key.chat_id)
            from core.action_journal import record_activity_async
            await record_activity_async('mute_chat',policy.key.chat_id,topic_id=policy.key.topic_id,activity_generation=data.visit.generation)
            return "muted"
        if choice == "stay_in_group" and review:
            if focus.renew(data.visit, self.clock()):
                from core.action_journal import record_activity_async
                await record_activity_async('stay_in_group',data.visit.key.chat_id,topic_id=data.visit.key.topic_id,activity_generation=data.visit.generation)
            return "stay_in_group"
        if choice == "enter_rest" or (review and choice not in ("plain_text", "reply_in_group")):
            focus.leave(data.visit.generation, "enter_rest" if choice == "enter_rest" else "review_timeout")
            return "enter_rest"
        if choice in ("plain_text", "reply_in_group"):
            plan = delivery.TurnContext.for_group(data, route).group_plan(choice, args)
            if not plan:
                return "grant_denied"
            plan = replace(plan, prior_turn_ids=tuple(prior_turn_ids))
            result = await delivery.deliver_group(self.controller, plan)
            if review and result in ("confirmed", "pending") and "stay_in_group" in permitted:
                focus.renew(data.visit, self.clock())
            for event in data.new:
                self.controller.record(attention.Signal(data.visit.policy, route, event, "focused"),
                                       "delivery", result, turn_id=turn_id)
            return choice if result == "confirmed" else result
        return choice

    async def process(self, visit, through, *, review):
        """Hold every selected source over I/O and release all holds on cancellation."""
        owner = uuid.uuid4().hex
        controller = self.controller
        route = await roster.resolve_route(controller.bot.app, visit.key)
        if not route or not visit.current() or not attention.awake():
            focus.leave(visit.generation, "access_denied")
            return "access_denied"
        def reserve(draft):
            tools = self.tools(draft, review=review)
            if review:
                tools.append(load_prompt("groups/review"))
            return tools

        try:
            data = await context.prepare(controller, visit, through, tools=reserve)
            with closing(db.get_conn()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                if not data.valid(conn):
                    return "cancelled"
                inbox.hold(conn, list(data.seen), owner, time.time()+120, priority=3)
            outcome = "internal_error"
            read_committed = False
            prior_turn_ids = []
            last_prelude = None

            async def prelude(text, choice, args):
                nonlocal read_committed, last_prelude
                from core.groups import outbox
                status = 'cancelled'
                refreshed = await roster.resolve_route(controller.bot.app, visit.key)
                async with controller.bot.messages.turn_lock:
                    if (not refreshed or refreshed.key != route.key or refreshed.kind != route.kind
                            or refreshed.telegram_group_id != route.telegram_group_id
                            or not visit.current() or not attention.awake() or controller.stopped
                            or choice not in {t['function']['name'] for t in self.tools(data, review=review)}):
                        return False
                    # Check native recipient and grants before any public speech,
                    # including when the actual tool would address another member.
                    if choice == 'reply_in_group' and not delivery.TurnContext.for_group(data, refreshed).group_plan(choice,args):
                        return False
                    if not read_committed:
                        if await self._read(data, refreshed, args, owner):
                            return False
                        read_committed = True
                    plan = delivery.TurnContext.for_group(data, refreshed).group_plan('plain_text', {'text':text})
                    if not plan:
                        return False
                    # Every prelude is its own logical send. Its exact confirmed
                    # receipt is the only own outgoing exempted from later freshness.
                    plan = replace(plan, turn_id=uuid.uuid5(uuid.UUID(owner),f'prelude-{len(prior_turn_ids)}').hex,
                                   prior_turn_ids=tuple(prior_turn_ids))
                    status = await delivery.deliver_group(controller, plan)
                    if status == 'pending':
                        # The normal TDLib update settles this existing outbox
                        # record. No retry or new send on timeout.
                        deadline = time.monotonic() + 12
                        while status == 'pending' and time.monotonic() < deadline and visit.current():
                            await asyncio.sleep(.2)
                            status = outbox.previous(plan.turn_id) or 'unknown'
                    if data.attempts:
                        data.attempts[-1]['prelude_delivery'] = {'status':status,
                            'texts':[text] if status == 'confirmed' else []}
                    audit.record_selected(visit.policy,'delivery',status,turn_id=owner)
                    if status != 'confirmed':
                        return False
                    prior_turn_ids.append(plan.turn_id)
                    last_prelude = plan
                    # A new contradictory event or revoked audience during the
                    # acknowledgement must stop the tool after the actual speech.
                    return delivery._conflict(controller, plan) is None

            try:
                choice, args = await self.generate(data, review=review, prelude=prelude)
                # Membership may have been lost during generation without a member update.
                # Refresh outside the turn lock, before committing even a silent display.
                refreshed = None
                if not controller.stopped and visit.current() and attention.awake():
                    refreshed = await roster.resolve_route(controller.bot.app, visit.key)
                async with controller.bot.messages.turn_lock:
                    if controller.stopped or not visit.current() or not attention.awake():
                        outcome = "cancelled"
                    elif (not refreshed or refreshed.key != visit.key or refreshed.kind != route.kind
                          or refreshed.telegram_group_id != route.telegram_group_id):
                        focus.leave(visit.generation, "access_denied")
                        outcome = "access_denied"
                    elif choice in ("invalid_response", "incomplete", "prelude_failed"):
                        outcome = choice
                    elif last_prelude is not None and delivery._conflict(controller,last_prelude):
                        # The accepted prelude is not authorization to act on a
                        # stale display after a later model/route await.
                        outcome = 'cancelled'
                    else:
                        for event in data.new:
                            controller.record(attention.Signal(visit.policy, route, event, "focused"),
                                              "choice", choice, turn_id=owner)
                        outcome = await self.apply(data, refreshed, choice, args, turn_id=owner, review=review,
                                                   read_committed=read_committed,prior_turn_ids=prior_turn_ids)
                        if read_committed and outcome == 'rebuild':
                            # The read frontier (and any confirmed prelude) is
                            # already committed. Let new input start a fresh turn.
                            outcome = 'cancelled'
            except budget.CallDenied as exc:
                outcome = exc.code
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            finally:
                # A cancelled/failed model request is still a turn, not an
                # invitation to repeat an external action during recovery.
                # An autonomous initial turn still gets a real scoped journal row.
                # Its existing visible source is for tracing only, never a fake invitation.
                traced = data.new or (data.seen[-1:] if not visit.anchor_id and visit.initial else ())
                for event in traced:
                    controller.record(attention.Signal(visit.policy, route, event, "focused"),
                                      "turn", outcome, turn_id=owner)
                if not traced and not visit.anchor_id and visit.initial:
                    audit.record_selected(visit.policy, "turn", outcome, turn_id=owner)
                turns.save(visit.policy, owner, data.attempts, data.seen, grants=data.permissions, kind="dialog")
            return outcome
        except context.ContextOverflow:
            focus.leave(visit.generation, "overload")
            return "overload"
        except context.ContextChanged:
            if visit.initial:
                focus.leave(visit.generation, "cancelled")
            return "cancelled"
        finally:
            with closing(db.get_conn()) as conn, conn:
                inbox.release(conn, owner)

    async def step(self):
        """Run at most one turn. Return a wakeup interval or wait for fresh input."""
        visit = focus.active()
        now = self.clock()
        if not visit or not visit.initial:
            self._entry_note = None
        if not visit:
            return None
        if now >= focus.idle_deadline(visit):
            focus.leave(visit.generation, "idle" if visit.last_contact else "silent_timeout")
            return None
        if self.generation != visit.generation:
            self.generation, self.retry_at = visit.generation, 0
        if self.retry_at > now:
            return self.retry_at - now
        with closing(db.get_conn()) as conn:
            events = pending(conn, visit)
        if not visit.initial and len(events) > BACKLOG:
            focus.leave(visit.generation, "overload")
            return None
        wait, through = schedule(visit, events, self.controller.bot.me, now)
        # Review on the next real batch. A pause between lines is not a decision to leave.
        if wait != 0:
            return wait
        async with self.controller.model_lock:
            if not visit.current():
                return 0
            # Keep the same choice of tools and timeout semantics across a slow call or rebuild.
            review = self.clock() >= visit.renew_at
            outcome = await self.process(visit, through, review=review)
            if outcome == "rebuild" and visit.current():
                with closing(db.get_conn()) as conn:
                    latest = inbox.boundary(conn, visit.key)
                    updated = focus.active(conn)
                if updated and updated.generation == visit.generation:
                    outcome = await self.process(updated, latest, review=review)
                    if outcome == "rebuild":
                        outcome = "silence"
        current = focus.active()
        if self._entry_note and self._entry_note[0] == visit.snapshot and (
                not current or current.snapshot != visit.snapshot or not current.initial):
            self._entry_note = None
        if not current or current.generation != visit.generation:
            return 0
        if review and current.renew_at == visit.renew_at:
            focus.leave(current.generation, "review_timeout")
            return None
        if current.seen_seq == visit.seen_seq and current.initial_done == visit.initial_done:
            if outcome in ("access_denied", "budget_exhausted", "price_unknown", "missing_key",
                           "unsupported_provider"):
                focus.leave(visit.generation, outcome)
                return None
            self.retry_at = self.clock() + 5
            return 5
        return 0

    async def run(self):
        """Wake on a new visit or a relevant arrival. Failures never spin or advance."""
        changed = self.controller.focus_changed
        while not self.controller.stopped:
            changed.clear()
            try:
                delay = await self.step()
            except Exception as exc:
                log.error("Group reader deferred (%s)", type(exc).__name__)
                self.retry_at = self.clock()+5
                delay = 5
            if delay == 0:
                await asyncio.sleep(0)
                continue
            try:
                current = focus.active()
                if current:
                    remaining = max(.01, focus.idle_deadline(current) - self.clock())
                    delay = min(delay, remaining) if delay else remaining
                await asyncio.wait_for(changed.wait(), delay)
            except TimeoutError:
                pass
