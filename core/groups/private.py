"""Private notifications while reading a group see only their own sender's preview."""
from __future__ import annotations

import asyncio

from core import db, presence
from core.delivery import deliver_messages
from core.groups.attention import awake
from core.groups.queue import focus_snapshot
from core.groups.tokens import encoded, shorten
from core.llm.persona import load_prompt
from core.tools.executor import notification_tools, single_action


async def choose(bot, client, chat_id, user_id, text, snapshot, interrupted) -> bool:
    """Return true only for a successful switch. Never send text to the open group."""
    if db.is_group_chat(chat_id):
        return False
    alias = db.get_chat_alias(chat_id)
    if not alias:
        return False
    expected = (snapshot["focus_chat_id"], snapshot["focus_topic_id"], snapshot["generation"])

    def valid():
        return (focus_snapshot() == expected and not interrupted() and awake()
                and db.get_chat_mute_until(chat_id) is None)

    tools = notification_tools(alias, writable=True)
    if not tools or not valid():
        return False
    peer = db.get_user_display_name(user_id)
    system = "\n\n".join(load_prompt(name) for name in
                         ("groups/interests", "persona/voice", "groups/private_notice"))
    preview = {"chat_alias": alias, "author": peer, "text": shorten(text, 700)}
    try:
        async with asyncio.timeout(30):
            answer = await bot.pipeline.main_llm.generate(
                messages=[{"role": "system", "content": system},
                          {"role": "user", "content": encoded(preview)}],
                tools=tools, tool_choice="auto", max_tokens=512, max_retries=1)
        if not valid() or answer.get("finish_reason") not in ("stop", "tool_calls"):
            return False
        calls = [c if isinstance(c, dict) else c.model_dump() for c in answer.get("tool_calls") or []]
        choice, args = single_action({"content": answer.get("thoughts"), "tool_calls": calls}, tools)
    except Exception:
        return False
    if not any(t["function"]["name"] == choice for t in notification_tools(alias, writable=True)):
        return False
    if choice == "enter_dialog":
        current = presence.enter_dialog(chat_id, peer, expected_generation=expected[-1], journal=False)
        return bool(current["focus_chat_id"] == chat_id and current["focus_topic_id"] is None
                    and current["generation"] == expected[-1] + 1)
    if choice == "send_message":
        async def guard(index):
            return valid()
        await deliver_messages(client=client, target=chat_id, bubbles=[args["text"]],
                               my_user_id=str(bot.me.id), via="send_message_brush_off",
                               before_bubble=guard)
    return False
