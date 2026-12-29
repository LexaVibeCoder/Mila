"""Turn-local routing and the single outbound delivery gateway.

Ordinary speech goes to the current dialog focus, never to the notification
sender by default. Explicit one-shot notes may grant a different target.

Keeping the chunk/context writes here means every sent bubble is recorded in
exactly the chat it was delivered to, and only after a successful send.
"""

from __future__ import annotations

import asyncio
import random
import re
import uuid
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from core.chat_activity import chat_activity
from core.events import GroupEvent, GroupRoute
from core.groups.policy import Policy
from core.context.buffer import push_message
from core.memory.indexer import get_indexer
from core.tg_adapter import mark_chat_read, send_text, send_typing, send_confirmed_prelude

# Identifiers that are not Telegram chats (pipeline/queue pseudo-chats).
PSEUDO_CHATS = frozenset({"", "proactive", "system"})


def is_chat_target(value: str | None) -> bool:
    """True when value can be passed to TDLib as a chat id."""
    raw = str(value or "").strip()
    return bool(raw) and raw not in PSEUDO_CHATS and raw.lstrip("-").isdigit()


@dataclass
class TurnContext:
    """Immutable identity of a turn + explicit delivery grants.

    ``chat_id`` and ``user_id`` identify the notification. ``presence`` is
    snapshotted at turn start and refreshed after this turn's transitions.
    Callers check it against global state before delivering.
    """

    turn_id: str
    chat_id: str
    user_id: str
    presence: dict = field(default_factory=dict)
    proactive: bool = False
    # Set only by the live private inbox (or an isolated Test Chat input).
    incoming_notification: bool = False
    _granted: list[str] = field(default_factory=list, repr=False)

    _original_sources: dict | None = field(default=None, init=False, repr=False)
    _group: object | None = field(default=None, init=False, repr=False)
    _route: GroupRoute | None = field(default=None, init=False, repr=False)

    @classmethod
    def for_group(cls, data, route: GroupRoute):
        """Freeze only the audience and labels actually displayed in this model turn."""
        visit = data.visit
        turn = cls(uuid.uuid4().hex, visit.key.chat_id, "", {
            "state": "dialog", "focus_chat_id": visit.key.chat_id,
            "focus_topic_id": visit.key.topic_id, "generation": visit.generation,
        })
        turn._group, turn._route = data, route
        return turn

    def group_plan(self, choice: str, args: dict) -> GroupPlan | None:
        """Consume the selection once. An invalid reply never becomes public speech."""
        from contextlib import closing
        from core import db
        from core.groups.attention import blocked
        from core.tools.executor import group_speech_allowed

        data, route = self._group, self._route
        self._group = self._route = None
        if data is None or not route or not route.can_send or route.key != data.visit.key:
            return None
        text = args.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 4096:
            return None
        parent = None
        if choice == "reply_in_group" and set(args) == {"message_ref", "text"}:
            ref = args.get("message_ref")
            parent = data.labels.get(ref) if isinstance(ref, str) else None
            if (not parent or not parent.candidate or parent not in data.seen or
                    parent.key != data.visit.key or blocked(parent.author_id)):
                return None
        elif choice != "plain_text" or set(args) != {"text"}:
            return None
        if not group_speech_allowed(reply=bool(parent)):
            return None
        with closing(db.get_conn()) as conn:
            if not data.valid(conn):
                return None
        return GroupPlan(self.turn_id, data.visit.policy, route, data.visit.snapshot,
                         "reply_in_group" if parent else "dialog", (text,), data.seen,
                         parent=parent, through=data.through, grants=data.permissions)

    def __post_init__(self) -> None:
        self.set_presence(self.presence)

    def set_presence(self, presence: dict) -> None:
        """Refresh the turn's focus after its own successful transition."""
        self._group = self._route = None
        self.presence = dict(presence)
        self._granted.clear()
        if self.mode == "dialog" and self.presence.get("focus_topic_id") is None:
            self.allow(self.presence.get("focus_chat_id"))

    def originals_current(self) -> bool:
        """The private draft may use a shared memory from a different chat."""
        if not self._original_sources:
            return True
        from contextlib import closing
        from core import db
        from core.memory import source_trace
        with closing(db.get_conn()) as conn:
            return source_trace.valid(conn, self._original_sources)

    @property
    def mode(self) -> str:
        return str(self.presence.get("state") or "rest")

    @property
    def presence_epoch(self) -> Optional[str]:
        return self.presence.get("updated_at")

    def allow(self, chat_id: str | None) -> None:
        """Explicitly allow one more delivery target for this turn."""
        cid = str(chat_id or "").strip()
        if self.presence.get('focus_topic_id') is None and is_chat_target(cid) and cid not in self._granted:
            self._granted.append(cid)

    def resolve_target(self, requested: str | None = None) -> Optional[str]:
        """Return a valid target, or None when the request is not allowed.

        The focus or the last explicit one-shot grant wins; the notification
        sender is not an implicit destination.
        """
        if requested is not None:
            raw = str(requested).strip()
            if raw in self._granted:
                return raw if is_chat_target(raw) else None
            return None
        if self._granted:
            return self._granted[-1]
        return None


@dataclass
class DeliveryResult:
    ok: bool
    target: Optional[str]
    sent: int = 0
    error: Optional[str] = None


@dataclass(frozen=True, slots=True)
class GroupPlan:
    """Sealed target and source revisions. No default destination or private fallback."""
    turn_id: str
    policy: Policy
    route: GroupRoute
    focus: tuple
    via: str
    parts: tuple[str, ...]
    seen: tuple[GroupEvent, ...]
    parent: GroupEvent | None = None
    notice: object | None = None
    through: int = 0
    grants: tuple[tuple[str, str], ...] = ()
    # Internal IDs of already confirmed preludes in this exact dialogue turn.
    # They are not model parameters and count separately toward the send cap.
    prior_turn_ids: tuple[str, ...] = ()

    @property
    def key(self):
        return self.policy.key


def plan_brush_off(controller, notice, args: dict) -> GroupPlan | None:
    """Consume only this notification's grant, even when the gateway fails."""
    from core.groups.queue import focus_snapshot
    from core.tools.executor import notification_tools

    signal = notice.primary
    text = args.get("text")
    if (not signal.direct or set(args) != {"chat_alias", "text"} or args["chat_alias"] != notice.alias or
            not isinstance(text, str) or not text.strip() or len(text) > 800 or
            not signal.policy.active or notice.focus != focus_snapshot() or
            signal.route.key != signal.policy.key or not notice.valid(controller)):
        return None
    tools = notification_tools(notice.alias, writable=signal.route.can_send)
    if not any(t["function"]["name"] == "send_message" for t in tools):
        return None
    with controller.stores.open(signal.policy, write=True) as conn:
        if not signal.policy.current(conn=conn) or not notice.valid(controller):
            return None
        claimed = conn.execute("""
            UPDATE group_notices SET granted=1 WHERE shown=? AND chat_id=? AND topic_id=?
            AND policy_version=? AND granted=0
        """, (notice.token, *notice.key.ids, signal.policy.version)).rowcount
        if claimed != len(notice.signals):
            return None
    reasons = tuple(s.event for s in notice.signals)
    return GroupPlan(notice.token, signal.policy, signal.route, notice.focus,
                     "send_message_brush_off", (text,), reasons + notice.clarifications,
                     notice=notice, through=max(e.seq for e in reasons))


def _permitted(controller, plan: GroupPlan) -> bool:
    from core import db
    from core.groups import attention, audience, inbox, outbox
    from core.groups.queue import focus_snapshot
    from contextlib import closing

    from core.tools.executor import group_speech_allowed
    if not group_speech_allowed(reply=bool(plan.parent)) or (plan.parent and attention.blocked(plan.parent.author_id)):
        return False
    if (controller.stopped or not plan.policy.active or not plan.policy.current() or
            plan.key != plan.route.key or not plan.route.can_send or not attention.awake() or
            focus_snapshot() != plan.focus):
        return False
    if plan.notice:
        if (plan.via != "send_message_brush_off" or plan.notice.key != plan.key or
                not plan.notice.primary.direct or plan.notice.token != plan.turn_id or len(plan.parts) != 1 or
                not plan.seen or not plan.notice.valid(controller)):
            return False
    elif plan.focus[:2] != plan.key.ids or plan.via not in ("dialog", "reply_in_group"):
        return False
    with closing(db.get_conn()) as conn:
        if not plan.notice:
            entry = conn.execute("""
                SELECT anchor_id,entry_seq,seen_seq,initial_done FROM group_visits
                WHERE generation=? AND chat_id=? AND topic_id=? AND ended IS NULL
            """, (plan.focus[2], *plan.key.ids)).fetchone()
            independent = bool(entry and not entry[0] and plan.through == entry[1])
            if not plan.seen and not (independent and entry[2] == plan.through and entry[3]
                                      and plan.via == 'dialog' and not plan.parent):
                return False
            if independent:
                from core.groups import community
                if plan.parent or not community.effective(conn, plan.policy)[1]:
                    return False
        return (not outbox.paused(conn, plan.key.chat_id) and
                all(audience.permits_original(conn, plan.policy, e) for e in plan.seen) and
                all(audience.allowed(conn, audience.Audience(plan.policy), kind, item)
                    for kind, item in plan.grants) and
                (not plan.parent or plan.parent in plan.seen and inbox.current(conn, plan.parent)))


def _conflict(controller, plan):
    from contextlib import closing
    from core import db
    from core.groups import freshness, outbox
    if not _permitted(controller, plan):
        return "cancelled"
    with closing(db.get_conn()) as conn:
        if outbox.limited(conn, plan):
            return "rate_limited"
        return freshness.conflict(conn, plan, controller.bot.me)


async def _check_route(controller, plan):
    from core.groups import outbox, roster
    if reason := _conflict(controller, plan):
        return reason
    try:
        async with asyncio.timeout(8):
            route = await roster.resolve_route(controller.bot.app, plan.key)
            if (not route or not route.can_send or route.key != plan.key or
                    route.telegram_group_id != plan.route.telegram_group_id or route.kind != plan.route.kind):
                return "access_denied"
            if route.slow_mode:
                if reason := _conflict(controller, plan):
                    return reason
                details = await controller.bot.app.getSupergroupFullInfo(supergroup_id=int(route.telegram_group_id))
                delay = getattr(details, "slow_mode_delay_expires_in", None)
                if delay is None:
                    return "access_denied"
                if delay > 0:
                    outbox.pause(plan.key.chat_id, delay)
                    return "rate_limited"
    except Exception:
        return "access_denied"
    return _conflict(controller, plan)


# These are local routing and history fields, never participant-facing addresses.
_GROUP_PROTOCOL = re.compile(
    r"""\b(?:group_[0-9a-f]{12}|u[0-9a-f]{10})\b|"""
    r"""["'](?:at|by|ref|to|reply_to|mentions_me|message_ref|chat_alias|chat_label|topic_alias|text_follows|gap_before|tool_calls)["']\s*:""",
    re.IGNORECASE,
)
# A model's stage direction is neither a public reply nor a valid empty turn.
_GROUP_ASIDE = re.compile(
    r"[\[(*_]\s*(?:молчу|молчание|тишина|пусто|silence|без ответа|не отвечаю)\s*[\])*_]",
    re.IGNORECASE,
)


async def deliver_group(controller, plan: GroupPlan) -> str:
    """Grant a single attempt per part. Any ambiguity stops the rest of the draft."""
    from core import tg_adapter
    from core.groups import archive, outbox
    from core.groups.models import QUIET_STOP

    if not plan.parts or any(not text.strip() or len(text) > 4096 for text in plan.parts):
        return "invalid_arguments"
    if any(QUIET_STOP in text or _GROUP_PROTOCOL.search(text) or _GROUP_ASIDE.fullmatch(text.strip())
           for text in plan.parts):
        return "unsafe_format"
    async with chat_activity(plan.key.chat_id):
        if before := outbox.previous(plan.turn_id):
            return before
        if refused := await _check_route(controller, plan):
            return refused
        if controller.typing.waiting(plan, controller.bot.me):
            await asyncio.sleep(.8)
            if refused := await _check_route(controller, plan):
                return refused
        typing = await tg_adapter.group_typing(controller.bot.app, plan.route)
        if typing.status == "failed":
            return "access_denied"
        if typing.retry_after:
            outbox.pause(plan.key.chat_id, typing.retry_after)
            return "rate_limited"
        await asyncio.sleep(random.uniform(0.3, 1.0))
        for i, text in enumerate(plan.parts):
            if refused := await _check_route(controller, plan):
                return "partial" if i else refused
            sending_id = outbox.reserve(plan, i)
            if not sending_id:
                return outbox.previous(plan.turn_id) or "cancelled"
            result = await tg_adapter.send_group_text(controller.bot.app, plan.route, text,
                parent_id=plan.parent.message_id if not i and plan.parent else "", sending_id=sending_id)
            status = outbox.settle(plan, i, result)
            if status != "confirmed":
                return "partial" if i else status
            archive.confirmed(controller, plan, i, result.confirmed_id)
    return "confirmed"


async def deliver_messages(
    *,
    client,
    target: str,
    bubbles: list[str],
    my_user_id: str,
    indexer=None,
    via: str = "bubbles",
    full_response: str = "",
    before_bubble: Callable[[int], Awaitable[bool]] | None = None,
) -> DeliveryResult:
    """Send text bubbles to ``target`` and record each one after the send.

    ``before_bubble(i)`` is an optional async guard called before each bubble
    and again after the typing delay (used for interruption checks);
    returning False aborts the rest of the batch without failing it.
    """
    cleans = [t for t in (bubbles or []) if (t or "").strip()]
    if not cleans:
        return DeliveryResult(ok=False, target=target, error="empty")
    from core.db import is_group_chat
    if not is_chat_target(target) or is_group_chat(target):
        return DeliveryResult(ok=False, target=target, error="invalid target")

    from core.contact_boundary import permitted as contact_permitted
    from core.tools.executor import note_allowed

    async def permitted(index):
        if before_bubble is not None and not await before_bubble(index):
            return False
        return (contact_permitted(target) and
                (via != "send_message_brush_off" or note_allowed()))

    async with chat_activity(target):
        return await _deliver(client, target, cleans, my_user_id, indexer, via, full_response, permitted)


async def _deliver(client, target, cleans, my_user_id, indexer, via, full_response, before_bubble):
    if indexer is None:
        try:
            indexer = get_indexer()
        except Exception:
            indexer = None

    print(f"\n[SENDING via {via}] {len(cleans)} bubble(s)... → chat {target}")
    if before_bubble is not None and not await before_bubble(0):
        return DeliveryResult(ok=False, target=target, error="interrupted")
    try:
        await send_typing(client, int(target))
    except Exception:
        pass
    await asyncio.sleep(random.uniform(0.3, 1.0))

    sent = 0
    sent_texts: list[str] = []
    interrupted = False
    journal_sources = []
    for i, clean in enumerate(cleans):
        if i > 0:
            if before_bubble is not None and not await before_bubble(i):
                interrupted = True
                break
            try:
                await send_typing(client, int(target))
            except Exception:
                pass
            await asyncio.sleep(random.uniform(0.3, 1.0))
        if before_bubble is not None and not await before_bubble(i):
            interrupted = True
            break
        try:
            if via == 'tool_prelude':
                message = await send_confirmed_prelude(client, int(target), clean)
            else:
                message = await send_text(client, int(target), clean,
                                          before_retry=lambda: before_bubble(i))
        except Exception as e:
            print(f"[Send Error] {target}: {e}")
            return DeliveryResult(ok=False, target=target, sent=sent,
                                  error=('confirmation timeout' if isinstance(e,TimeoutError) else 'delivery unconfirmed')
                                  if via=='tool_prelude' else str(e))

        sent += 1
        if sent == 1:
            # Preparing a reply does not change needs. A real accepted bubble does.
            try:
                from core.needs.tracker import get_tracker
                get_tracker().apply_action_effect("send_message")
            except Exception:
                pass  # The message has already been accepted; never retry the send.
        sent_text = getattr(message, "text", None) or clean
        sent_texts.append(sent_text)
        # The message is already delivered: record it in the SAME chat.
        # A storage failure must not trigger a re-send (that would duplicate),
        # so both writes are best-effort and independent.
        chunk_id = None
        if indexer is not None:
            try:
                chunk_id = indexer.add_chunk(
                    target, my_user_id, content=sent_text,
                    llm_full_response=full_response or clean,
                    telegram_message_id=getattr(message, "id", None),
                    role="assistant", created_at=getattr(message, "date", None),
                )
            except Exception as e:
                print(f"[Delivery] chunk write failed for {target}: {e}")
        if not chunk_id and getattr(message,"id",None):
            from core.memory.originals import withdrawn
            if withdrawn(target,message.id):
                sent_texts.pop()
                continue
        if chunk_id:
            journal_sources.append(chunk_id)
        try:
            push_message(target, sent_text, source_chunk_id=chunk_id,
                         role="assistant")
        except Exception as e:
            print(f"[Delivery] buffer write failed for {target}: {e}")
        print(f"[✓] Bubble {i + 1}/{len(cleans)} sent")

    # Only the explicit one-shot send_message tool goes into the action
    # journal. Ordinary dialog bubbles stay in the chat context; the global
    # journal is about state/location and deliberate outbound notes, not every
    # reply. Record after a real send, not when the tool merely returns ready.
    if sent and via == "send_message_brush_off":
        await mark_chat_read(client, int(target))
        try:
            from core.action_journal import record_send_message
            record_send_message(target, " ".join(sent_texts), source_ids=journal_sources)
        except Exception as e:
            print(f"[Delivery] journal write failed for {target}: {e}")

    return DeliveryResult(ok=not interrupted, target=target, sent=sent, error="interrupted" if interrupted else None)
