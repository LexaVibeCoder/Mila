"""A pre-tool utterance is confirmed once, never retried on ambiguity."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pytdbot import types as td

from core.tg_adapter import note_prelude_ack, send_confirmed_prelude, _prelude_waiters


def message(mid, chat=10001, pending=False):
    return td.Message(id=mid,chat_id=chat,is_outgoing=True,
        sending_state=td.MessageSendingStatePending() if pending else None)


@pytest.mark.parametrize('early',[False,True])
async def test_exact_confirmation_before_or_after_send_return(early):
    client=SimpleNamespace()
    receipt=td.UpdateMessageSendSucceeded(message=message(7),old_message_id=-1)
    async def send(**kwargs):
        assert kwargs['chat_id']==10001
        if early:
            note_prelude_ack(client,receipt)
        else:
            asyncio.get_running_loop().call_soon(note_prelude_ack,client,receipt)
        return message(-1,pending=True)
    client.sendTextMessage=AsyncMock(side_effect=send)
    result=await send_confirmed_prelude(client,10001,'Пока',timeout=.2)
    assert result.id==7
    client.sendTextMessage.assert_awaited_once()
    assert not _prelude_waiters


@pytest.mark.parametrize('failure',['wrong_chat','wrong_id','failed','timeout'])
async def test_ambiguous_or_failed_confirmation_never_retries(failure):
    client=SimpleNamespace()
    async def send(**_):
        if failure!='timeout':
            receipt=td.UpdateMessageSendSucceeded(message=message(7,chat=20002 if failure=='wrong_chat' else 10001),
                old_message_id=-2 if failure=='wrong_id' else -1)
            note_prelude_ack(client,receipt,failed=failure=='failed')
        return message(-1,pending=True)
    client.sendTextMessage=AsyncMock(side_effect=send)
    with pytest.raises((RuntimeError,TimeoutError)):
        await send_confirmed_prelude(client,10001,'Пока',timeout=.05)
    client.sendTextMessage.assert_awaited_once()
    note_prelude_ack(client,td.UpdateMessageSendSucceeded(message=message(7),old_message_id=-1))
    assert not _prelude_waiters


async def test_immediate_confirmation():
    client=SimpleNamespace(sendTextMessage=AsyncMock(return_value=message(7)))
    assert (await send_confirmed_prelude(client,10001,'Пока')).id==7
    client.sendTextMessage.assert_awaited_once()
