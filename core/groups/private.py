"""Private interruptions use the sender's own social context, never the group transcript."""
from __future__ import annotations

import asyncio
from contextlib import closing

from core import db, presence
from core.contact_boundary import permitted as contact_permitted
from core.delivery import deliver_messages
from core.groups.queue import focus_snapshot
from core.groups.tokens import shorten
from core.llm.persona import build_acting_prompt, private_relationship
from core.llm.turn_memory import notice_messages
from core.memory.portraits import get_portrait
from core.tools.executor import notification_tools, single_action


async def choose(bot, client, chat_id, user_id, text, snapshot, interrupted, on_consumed=None) -> bool:
    """Return true only for a successful switch. Never send text to the open group."""
    if db.is_group_chat(chat_id):
        return False
    alias = db.get_chat_alias(chat_id)
    if not alias:
        return False
    expected = (snapshot["focus_chat_id"], snapshot["focus_topic_id"], snapshot["generation"])

    def valid():
        return (focus_snapshot() == expected and not interrupted()
                and contact_permitted(chat_id))

    tools = notification_tools(alias, writable=True, group=False)
    if not tools or not valid():
        return False
    peer = db.get_user_display_name(user_id)
    activity={}
    system = build_acting_prompt("groups/private_notice", target_chat=chat_id, activity_out=activity)
    preview = {"chat_alias": alias, "chat_label": f"Личка · {alias}",
               "author": peer, "relationship": private_relationship(user_id),
               "text": shorten(text, 700)}
    with closing(db.get_conn()) as conn:
        portrait = get_portrait(conn, user_id)
        if portrait:
            preview["portrait"] = shorten(portrait["card"], 240)
    try:
        async with asyncio.timeout(30):
            answer = await bot.pipeline.main_llm.generate(
                messages=notice_messages(system, preview, tools, private=True, activity=activity.get("self_activity")),
                tools=tools, tool_choice="auto", max_tokens=512, max_retries=1)
        if not valid() or answer.get("finish_reason") not in ("stop", "tool_calls"):
            return False
        calls = [c if isinstance(c, dict) else c.model_dump() for c in answer.get("tool_calls") or []]
        choice, args = single_action({"content": answer.get("thoughts"), "tool_calls": calls}, tools)
    except Exception:
        return False
    if not any(t["function"]["name"] == choice for t in notification_tools(alias, writable=True, group=False)):
        return False
    if choice == "enter_dialog":
        current = presence.enter_dialog(chat_id, peer, expected_generation=expected[-1], journal=False)
        return bool(current["focus_chat_id"] == chat_id and current["focus_topic_id"] is None
                    and current["generation"] == expected[-1] + 1)
    if choice == "send_message":
        async def guard(index):
            return valid()
        result = await deliver_messages(client=client, target=chat_id, bubbles=[args["text"]],
                               my_user_id=str(bot.me.id), via="send_message_brush_off",
                               before_bubble=guard)
        if on_consumed and (getattr(result,"consumed",False) or result.sent):
            on_consumed()
    return False
