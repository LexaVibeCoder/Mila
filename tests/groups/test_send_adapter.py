"""Use the pinned pytdbot sendMessage binding and inspect the actual TD objects."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pytdbot import Client, types as td

from core import tg_adapter as tg
from core.events import ConversationKey, GroupRoute


@pytest.fixture
def route():
    return GroupRoute(ConversationKey("-10", "3"), "forum", "77", can_send=True)


async def test_typed_pending_and_confirmed(route, telegram):
    reply = td.MessageReplyToMessage(chat_id=-10, message_id=17)
    pending = telegram(-4, reply_to=reply, sending_state=td.MessageSendingStatePending(sending_id=8))
    fake = SimpleNamespace(invoke=AsyncMock(return_value=pending))
    fake.sendMessage = Client.sendMessage.__get__(fake)
    result = await tg.send_group_text(fake, route, "line", parent_id="17", sending_id=8)
    assert result.status == "pending" and result.temporary_id == "-4" and not result.confirmed_id
    raw = fake.invoke.await_args.args[0]
    assert raw["@type"] == "sendMessage" and raw["chat_id"] == -10
    assert raw["topic_id"].to_dict() == {"@type": "messageTopicForum", "forum_topic_id": 3}
    assert raw["reply_to"].to_dict()["message_id"] == 17
    assert raw["reply_to"].to_dict()["@type"] == "inputMessageReplyToMessage"
    assert raw["options"].sending_id == 8
    assert raw["input_message_content"].text.text == "line"
    assert tg.group_send_result(telegram(18, reply_to=reply), route.key, "17").confirmed_id == "18"
    assert tg.group_send_result(telegram(18), route.key, "17").status == "unknown"
    assert tg.group_send_result(telegram(18, topic_id=None), route.key).status == "unknown"


async def test_no_downgrade_or_retry(route, telegram):
    fake = SimpleNamespace(sendMessage=AsyncMock(side_effect=TimeoutError()))
    assert (await tg.send_group_text(fake, replace(route, kind="supergroup"), "note")).status == "invalid_target"
    assert (await tg.send_group_text(fake, route, "note", parent_id="0")).status == "invalid_target"
    fake.sendMessage.assert_not_called()
    assert (await tg.send_group_text(fake, route, "note")).status == "unknown"
    fake.sendMessage.assert_awaited_once()

    async def legacy(chat_id, text):
        raise AssertionError("Should not send to the general topic")
    fake.sendMessage = legacy
    assert (await tg.send_group_text(fake, route, "note")).status == "invalid_target"


async def test_plain_group_and_rate_limit(route):
    route = replace(route, key=ConversationKey("-10"), kind="basic_group")
    fake = SimpleNamespace(sendMessage=AsyncMock(return_value=td.Error(code=429, message="SLOWMODE_WAIT_65")))
    result = await tg.send_group_text(fake, route, "line")
    assert result.status == "rate_limited" and result.retry_after == 65
    assert fake.sendMessage.await_args.kwargs["topic_id"] is None
    assert fake.sendMessage.await_args.kwargs["reply_to"] is None
