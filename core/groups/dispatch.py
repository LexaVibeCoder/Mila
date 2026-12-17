"""Account-level selection of a compact, audience-isolated notification."""
from __future__ import annotations

import asyncio
import logging
from contextlib import closing
from dataclasses import replace
from datetime import datetime

from core import db
from core.groups import audience, bookmarks, inbox, liquid, turns
from core.groups.queue import focus_snapshot
from core.groups.tokens import shorten
from core.local_time import local_zone, now_local
from core.needs.tracker import get_tracker
from core.tools.executor import notification_tools

log = logging.getLogger(__name__)


def activity() -> dict:
    """Observe occupation without exposing a chat ID, name, note or transcript."""
    state = "rest"
    with closing(db.get_conn()) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='presence_state'").fetchone():
            row = conn.execute("SELECT state FROM presence_state WHERE id=1").fetchone()
            if row and row[0] in ("dialog", "working", "sleep"):
                state = row[0]
    return {"state": state, "fatigue": round(get_tracker().get_needs()["fatigue"], 2),
            "time": now_local().isoformat(timespec="minutes")}


def preview(controller, notice, occupation: dict):
    """Keep the caller and the latest clarifications, without a second history."""
    signal = notice.primary
    event, route = signal.event, signal.route
    with controller.stores.open(signal.policy) as conn:
        thread = {s.event.message_id for s in notice.signals}
        lines = [s.event for s in notice.signals]
        # A later direct mention can outrank earlier merged signals. Count the
        # visible incoming lines since the first signal, including unrelated ones.
        new_ids = thread.copy()
        rows = inbox.timeline(conn, notice.key, after=min(line.seq for line in lines))
        relationships, initiative = liquid._relationships(
            signal.policy, {event.author_id: "caller"}, str(controller.bot.me.id))
        if initiative:
            history = inbox.timeline(conn, notice.key, through=event.seq-1,
                                     before_id=event.message_id, limit=5)
            initiative = liquid.ongoing(event, (r for r in history
                                        if audience.permits_original(conn, signal.policy, r)))
        for row in rows:
            if not row.candidate or not audience.permits_original(conn, signal.policy, row):
                continue
            new_ids.add(row.message_id)
            if (row.seq > event.seq and row.message_id not in thread and
                    (row.parent_id in thread or row.author_id == event.author_id)):
                lines.append(row)
                thread.add(row.message_id)
        # A question such as "which one?" needs its subject. Never guess a missing parent
        # from a different branch. The caller and subsequent corrections retain priority.
        if len(lines) < 3:
            earlier = ((inbox.message(conn, notice.key, event.parent_id),) if event.parent_id
                       else bookmarks.anchors(conn, event))
            for row in earlier:
                if (row and row.seq < event.seq and row.message_id not in thread
                        and int(row.message_id) < int(event.message_id)
                        and audience.permits_original(conn, signal.policy, row)):
                    lines.append(row)
                    thread.add(row.message_id)
                    if len(lines) == 3:
                        break
    tail = sorted((line for line in lines if line != event), key=lambda x: x.seq)[-2:]
    # Bind the grant to the exact extra revisions shown, without consuming new notices.
    extras = tuple(line for line in tail if not any(s.event == line for s in notice.signals))
    displayed = tuple(sorted((event, *tail), key=lambda e: e.seq))
    return replace(notice, clarifications=extras, displayed=displayed), {
        "occupation": occupation, "chat_alias": notice.alias,
        "group": shorten(route.title or "", 100), "topic": shorten(route.topic_name or "", 80),
        "reason": signal.reason, "new_count": len(new_ids),
        "closeness": relationships.get("caller", "unknown"), "initiative": initiative,
        "group_type": relationships["group"],
        "lines": [{"author": "Мила" if line.author_kind == "self" else shorten(line.author_name or "участник", 60),
                   "time": datetime.fromtimestamp(line.sent, local_zone()).isoformat(timespec="minutes"),
                   "text": shorten(line.body, 300), "trigger": line == event}
                  for line in displayed],
    }


async def choose(controller, notice, packet):
    """Freeze tools at selection and validate again before handing over the action."""
    route = notice.primary.route
    if not notice.valid(controller):
        return "cancelled", {}
    tools = notification_tools(notice.alias, writable=route.can_send)
    if not tools:
        return "forbidden_tool", {}
    from core.pipeline import ThinkPipeline
    choice, args = await ThinkPipeline.group_notification(notice, packet, tools)
    if not notice.valid(controller):
        return "cancelled", {}
    current = notification_tools(notice.alias, writable=route.can_send)
    if choice in ("enter_dialog", "send_message") and not any(
            t["function"]["name"] == choice for t in current):
        return "forbidden_tool", {}
    return choice, args


async def dispatch(controller) -> bool:
    """Use short turn-lock sections. No notification model call owns the focus."""
    notices = controller.notices
    async with controller.bot.messages.turn_lock:
        occupation = activity()
        notice = notices.take(busy=occupation["state"] in ("dialog", "working") or occupation["fatigue"] > .7)
    if notice is None:
        return False
    for signal in notice.signals:
        controller.record(signal, "notification", "shown", turn_id=notice.token)
    outcome = "internal_error"
    stage = "choice"
    try:
        async with controller.model_lock:
            if not notice.valid(controller):
                outcome = "cancelled"
                return True
            notice, packet = preview(controller, notice, occupation)
            choice, args = await choose(controller, notice, packet)
        async with controller.bot.messages.turn_lock:
            if not notice.valid(controller):
                outcome = "cancelled"
            elif notice.primary.policy.mode == "shadow":
                outcome = choice
            elif focus_snapshot() != notice.focus:
                outcome = "covered" if focus_snapshot()[:2] == notice.key.ids else "requeue"
            elif choice == "enter_dialog":
                for signal in notice.signals:
                    controller.record(signal, "choice", choice, turn_id=notice.token)
                stage = "focus"
                outcome = await controller.enter(notice)
            elif choice == "send_message":
                for signal in notice.signals:
                    controller.record(signal, "choice", choice, turn_id=notice.token)
                stage = "delivery"
                outcome = await controller.brush_off(notice, args)
            else:
                outcome = choice
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    finally:
        notices.finish(notice, outcome)
        for signal in notice.signals:
            controller.record(signal, stage, outcome, turn_id=notice.token)
        turns.save(notice.primary.policy, notice.token, notice.attempts, notice.displayed)
    return True


async def run(controller):
    """One selector per account. Yield between actions to waiting private workers."""
    notices = controller.notices
    while not controller.stopped:
        notices.changed.clear()
        if notices.routes:
            try:
                if await dispatch(controller):
                    await asyncio.sleep(0)
                    continue
            except Exception as exc:
                log.error("Group invitation failed (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(notices.changed.wait(), 1 if notices.routes else None)
        except TimeoutError:
            pass
