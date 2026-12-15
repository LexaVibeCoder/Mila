"""Account-level selection of a compact, audience-isolated notification."""
from __future__ import annotations

import asyncio
import logging
from contextlib import closing
from dataclasses import replace
from datetime import datetime

from core import db
from core.groups import audience, inbox, liquid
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
        rows = inbox.timeline(conn, notice.key, after=event.seq)
        for row in rows:
            if (row.candidate and row.message_id not in thread and
                    audience.permits_original(conn, signal.policy, row) and
                    (row.parent_id in thread or row.author_id == event.author_id)):
                lines.append(row)
                thread.add(row.message_id)
    tail = sorted((line for line in lines if line != event), key=lambda x: x.seq)[-2:]
    relationships, initiative = liquid._relationships(
        signal.policy, {event.author_id: "caller"}, str(controller.bot.me.id))
    # Bind the grant to the exact extra revisions shown, without consuming new notices.
    extras = tuple(line for line in tail if not any(s.event == line for s in notice.signals))
    return replace(notice, clarifications=extras), {
        "occupation": occupation, "chat_alias": notice.alias,
        "group": shorten(route.title or "", 100), "topic": shorten(route.topic_name or "", 80),
        "reason": signal.reason, "new_count": 1 + len(rows),
        "closeness": relationships.get("caller", "unknown"), "initiative": initiative,
        "group_type": relationships["group"],
        "lines": [{"author": shorten(line.author_name or "участник", 60),
                   "time": datetime.fromtimestamp(line.sent, local_zone()).isoformat(timespec="minutes"),
                   "text": shorten(line.body, 300)} for line in (event, *tail)],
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
        controller.record(signal, "notification", "shown")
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
                    controller.record(signal, "choice", choice)
                stage = "focus"
                outcome = await controller.enter(notice)
            elif choice == "send_message":
                for signal in notice.signals:
                    controller.record(signal, "choice", choice)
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
            controller.record(signal, stage, outcome)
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
