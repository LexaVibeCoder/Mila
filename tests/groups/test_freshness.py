"""One rebuild for a relevant correction, no interruption from unrelated activity."""
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from pytdbot import types as td

from core import delivery, presence
from core.events import GroupEvent
from core.groups import focus, inbox, models
from core.groups.policy import GroupOptions, configure_group, policy_for


@pytest.fixture
def live(bot, invitation, telegram, monkeypatch, database, request):
    if cap := getattr(request, "param", None):
        configure_group("-10", invitation.policy.options.model_copy(update={"sends_per_minute": cap}))
        signal = replace(invitation, policy=policy_for(invitation.policy.key))
        assert bot.groups.notices.enqueue(signal) == "queued"
        with database:
            database.execute("UPDATE group_notices SET ready=0")
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    monkeypatch.setattr(delivery.random, "uniform", lambda *_: 0)
    bot.app.sendChatAction = AsyncMock(return_value=td.Ok())
    bot.app.sendMessage = AsyncMock(return_value=telegram(
        15, is_outgoing=True, sender_id=td.MessageSenderUser(user_id=42),
        reply_to=td.MessageReplyToMessage(chat_id=-10, message_id=7)))
    return visit


def answer():
    return {"tool_calls": [{"type": "function", "function": {"name": "reply_in_group",
            "arguments": json.dumps({"message_ref": "m1", "text": "line"})}}]}


@pytest.mark.parametrize("kind, count, deliveries", [
    ("sticker", 1, 1), ("same_author", 2, 1), ("thread", 2, 1), ("direct", 2, 1),
    ("twice", 2, 0), ("edit", 2, 1), ("deleted", 1, 0),
])
async def test_chain_changes(live, bot, database, monkeypatch, kind, count, deliveries):
    messages_seen = []

    async def generate(messages, *args, **kwargs):
        messages_seen.append(messages)
        i = len(messages_seen)
        if i == 1 or kind == "twice":
            with database:
                if kind == "deleted":
                    inbox.remove(database, "-10", "7")
                elif kind == "edit":
                    inbox.accept(database, GroupEvent(live.key, "7", "101", 123, "correction", version=1))
                else:
                    inbox.accept(database, GroupEvent(
                        live.key, str(7+i), "101" if kind == "same_author" else "102", 127,
                        "correction", parent_id="7" if kind == "thread" else "",
                        kind="sticker" if kind == "sticker" else "text",
                        mentions=("42",) if kind in ("direct", "twice") else ()))
        return answer()

    monkeypatch.setattr(models, "complete", generate)
    await bot.groups.dialog.step()
    assert len(messages_seen) == count
    if count > 1:
        assert "correction" in str(messages_seen[1])
    assert bot.app.sendMessage.await_count == deliveries


@pytest.mark.parametrize("change", ["switch", "mute", "rights", "sleep", "disabled"])
async def test_revocation_after_typing(live, bot, database, monkeypatch, change, runtime):
    monkeypatch.setattr(models, "complete", AsyncMock(return_value=answer()))

    async def typing(**kwargs):
        if change == "switch":
            presence.enter_rest(journal=False)
        elif change == "mute":
            configure_group("-10", GroupOptions(mode="active", topics=["3"], mute_until=10**10))
        elif change == "rights":
            bot.app.getChat.return_value.permissions.can_send_basic_messages = False
        elif change == "sleep":
            presence.enter_sleep_note()
        else:
            runtime.set("tools.send_message", False)
        return td.Ok()
    bot.app.sendChatAction.side_effect = typing
    await bot.groups.dialog.step()
    bot.app.sendChatAction.assert_awaited_once()
    bot.app.sendMessage.assert_not_called()


@pytest.mark.parametrize("live", [10], indirect=True)
async def test_per_group_rate_limit(live, bot, database, monkeypatch):
    import time
    with database:
        for i in range(10):
            database.execute("""
                INSERT INTO group_sends(turn_id,part,total,chat_id,topic_id,policy_version,via,parent_id,sending_id,temporary_id,confirmed_id,status,created,updated,generation) VALUES(?,0,1,'-10','4','v','dialog','',1,NULL,NULL,'unknown',?,?,NULL)
            """, (str(i), time.time(), time.time()))
    monkeypatch.setattr(models, "complete", AsyncMock(return_value=answer()))
    await bot.groups.dialog.step()
    bot.app.sendChatAction.assert_not_called()
    bot.app.sendMessage.assert_not_called()
