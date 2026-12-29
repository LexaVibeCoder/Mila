"""One group speech act, addressed only through labels from the current display."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from pytdbot import types as td

from core import delivery
from core.groups import context, focus, inbox, models


def reply(ref, **extra):
    args = {"message_ref": ref, "text": "line", **extra}
    return {"tool_calls": [{"type": "function", "function": {
        "name": "reply_in_group", "arguments": json.dumps(args)}}]}


@pytest.fixture
def reading(invitation, bot, database, monkeypatch, telegram):
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    monkeypatch.setattr(delivery.random, "uniform", lambda *_: 0)
    bot.app.sendChatAction = AsyncMock(return_value=td.Ok())

    next_id=8
    async def send(**params):
        nonlocal next_id
        parent = params.get("reply_to")
        mid=next_id
        next_id+=1
        return telegram(mid, sender_id=td.MessageSenderUser(user_id=42), is_outgoing=True,
                        reply_to=td.MessageReplyToMessage(chat_id=-10, message_id=parent.message_id)
                        if parent else None)
    bot.app.sendMessage = AsyncMock(side_effect=send)
    return context.build(database, visit, visit.entry_seq, bot.me)


@pytest.mark.parametrize("answers, target", [
    ([{"content": "line"}], "all"), ([reply("m1")], "native"),
    ([reply("m9"), reply("m1")], "native"),
    ([reply("m9"), reply("m9")], None), ([reply("m9"), {"content": "unsafe"}], None),
    ([reply(7)], None), ([reply("m1", user_id="101")], None),
    ([{"tool_calls": [{"type": "function", "function": {"name": "send_message", "arguments": "{}"}}]}], None),
    # Exact same text alongside a native reply must NOT become two messages.
    ([{**reply("m1"), "content": "line"}], "native"),
])
async def test_speech_and_unknown_ref(reading, bot, monkeypatch, answers, target):
    request = AsyncMock(side_effect=answers)
    monkeypatch.setattr(models, "complete", request)
    assert await bot.groups.dialog.step() == 0
    assert request.await_count == len(answers)
    tools = request.await_args_list[0].args[1]
    if len(answers) == 2:
        assert [t["function"]["name"] for t in request.await_args.args[1]] == ["reply_in_group"]
    assert [t["function"]["name"] for t in tools] == ["reply_in_group", "enter_rest", "mute_chat", "search_memory"]
    assert tools[0]["function"]["parameters"]["properties"]["message_ref"]["enum"] == ["m1"]
    if not target:
        bot.app.sendMessage.assert_not_called()
        return
    bot.app.sendMessage.assert_awaited_once()
    params = bot.app.sendMessage.await_args.kwargs
    assert params["chat_id"] == -10 and params["topic_id"].forum_topic_id == 3
    if target == "native":
        assert params["reply_to"].message_id == 7
    else:
        assert params["reply_to"] is None


async def test_group_prelude_before_rest(reading,bot,monkeypatch):
    send=bot.app.sendMessage.side_effect
    async def checked_send(**kwargs):
        assert focus.active() and focus.active().generation==reading.visit.generation
        assert kwargs['topic_id'].forum_topic_id==3
        assert kwargs['input_message_content'].text.text=='Пока'
        return await send(**kwargs)
    bot.app.sendMessage.side_effect=checked_send
    monkeypatch.setattr(models,'complete',AsyncMock(return_value={'content':'Пока','tool_calls':[
        {'type':'function','function':{'name':'enter_rest','arguments':'{}'}}]}))
    await bot.groups.dialog.step()
    bot.app.sendMessage.assert_awaited_once()
    assert focus.active() is None


async def test_group_pending_prelude_confirmation_precedes_rest(reading,bot,monkeypatch,telegram):
    from core.groups import outbox
    async def send(**kwargs):
        confirmed=telegram(8,sender_id=td.MessageSenderUser(user_id=42),is_outgoing=True)
        receipt=td.UpdateMessageSendSucceeded(message=confirmed,old_message_id=-4)
        async def ack():
            await asyncio.sleep(.01)
            assert focus.active() and focus.active().generation==reading.visit.generation
            assert outbox.acknowledge(receipt)=='confirmed'
        asyncio.create_task(ack())
        return telegram(-4,sender_id=td.MessageSenderUser(user_id=42),is_outgoing=True,
                        sending_state=td.MessageSendingStatePending(sending_id=kwargs['options'].sending_id))
    bot.app.sendMessage.side_effect=send
    monkeypatch.setattr(models,'complete',AsyncMock(return_value={'content':'Пока','tool_calls':[
        {'type':'function','function':{'name':'enter_rest','arguments':'{}'}}]}))
    await bot.groups.dialog.step()
    bot.app.sendMessage.assert_awaited_once()
    assert focus.active() is None


async def test_group_prelude_before_search_and_final(reading,bot,monkeypatch):
    async def recall(*args):
        bot.app.sendMessage.assert_awaited_once()
        return []
    monkeypatch.setattr(bot.groups.dialog.recall,'find',recall)
    model=AsyncMock(side_effect=[{'content':'Секунду','tool_calls':[
        {'type':'function','function':{'name':'search_memory','arguments':'{"source":"facts","query":"alpha"}'}}]},
        {'content':'Вспомнила'}])
    monkeypatch.setattr(models,'complete',model)
    await bot.groups.dialog.step()
    assert bot.app.sendMessage.await_count==2
    assert all(c.kwargs['topic_id'].forum_topic_id==3 for c in bot.app.sendMessage.await_args_list)
    assert [c.kwargs['input_message_content'].text.text for c in bot.app.sendMessage.await_args_list]==['Секунду','Вспомнила']
    assert any(m=={'role':'assistant','content':'Секунду'} for m in model.await_args_list[1].args[0])


@pytest.mark.parametrize('bad', [True,False])
async def test_group_invalid_or_failed_prelude_no_state_tool(reading,bot,monkeypatch,bad):
    if bad:
        message={'content':'Пока','tool_calls':[{'type':'function','function':{'name':'unknown_action','arguments':'{}'}}]}
    else:
        message={'content':'Пока','tool_calls':[{'type':'function','function':{'name':'enter_rest','arguments':'{}'}}]}
        bot.app.sendMessage.side_effect=None
        bot.app.sendMessage.return_value=td.Error(code=400,message='fake')
    monkeypatch.setattr(models,'complete',AsyncMock(return_value=message))
    await bot.groups.dialog.step()
    assert focus.active() is not None
    assert bot.app.sendMessage.await_count==(0 if bad else 1)


async def test_vanished_parent_is_terminal(reading, bot, database, invitation):
    turn = delivery.TurnContext.for_group(reading, invitation.route)
    turn.allow("201")
    assert turn.resolve_target() is None
    plan = turn.group_plan("reply_in_group", {"message_ref": "m1", "text": "line"})
    assert not turn.group_plan("plain_text", {"text": "fallback"})
    with database:
        inbox.remove(database, "-10", "7")
    assert await delivery.deliver_group(bot.groups, plan) == "cancelled"
    bot.app.sendMessage.assert_not_called()


async def test_revoked_tool(reading, bot, invitation, runtime):
    turn = delivery.TurnContext.for_group(reading, invitation.route)
    runtime.set("tools.send_message", False)
    assert "reply_in_group" not in str(bot.groups.dialog.tools(reading))
    assert not turn.group_plan("plain_text", {"text": "line"})


@pytest.mark.parametrize("output", [
    {"content": '{"at":"01.01 00:01","by":"Мила","ref":"m1","text":"line","new":true}'},
    {"content": 'prefix ```json\n{"message_ref": "m1", "text": "line"}\n```'},
    {"content": "u0123456789, line"},
    {"content": "(молчу)"},
    {"content": "(пусто)"},
    {"content": " [Молчание] "},
    {"content": "*не отвечаю*"},
    {"content": "prefix <|no_reply|>"},
    reply("m1", text="(тишина)"),
    reply("m1", text='{"to":"m1","text":"line"}'),
    reply("m1", text="group_0123456789ab"),
])
async def test_history_echo_is_never_delivered(reading, bot, monkeypatch, database, output):
    monkeypatch.setattr(models, "complete", AsyncMock(return_value=output))
    await bot.groups.dialog.step()
    bot.app.sendChatAction.assert_not_called()
    bot.app.sendMessage.assert_not_called()
    assert database.execute("SELECT 1 FROM group_log WHERE reason='unsafe_format'").fetchone()


async def test_real_reply_about_silence_is_not_a_marker(reading, bot, monkeypatch):
    message = {"content": "Название «Тишина» подходит для этой песни."}
    monkeypatch.setattr(models, "complete", AsyncMock(return_value=message))
    await bot.groups.dialog.step()
    bot.app.sendMessage.assert_awaited_once()


async def test_group_actual_successful_recall_and_mute_activity(reading,bot,database,originals,monkeypatch):
    from core import action_journal
    from core.groups import audience
    from core.groups import recall
    # Authorised original, not a mock grant; tool returns actual usable scoped hits.
    event=originals(6,'synthetic-recall-canary')
    with database:
        chunk=database.execute('SELECT chunk_id FROM group_message_meta WHERE chat_id=? AND message_id=?',(event.key.chat_id,event.message_id)).fetchone()[0]
    assert audience.allowed(database,audience.Audience(reading.visit.policy),'message',chunk)
    monkeypatch.setattr(bot.groups.dialog.recall,'find',AsyncMock(return_value=[('message',chunk,{'text':'synthetic-recall-canary'})]))
    request=AsyncMock(side_effect=[{'tool_calls':[{'type':'function','function':{'name':'search_memory','arguments':'{"source":"messages","query":"canary"}'}}]}, {'tool_calls':[{'type':'function','function':{'name':'mute_chat','arguments':'{"duration_minutes":5}'}}]}])
    monkeypatch.setattr(models,'complete',request)
    await bot.groups.dialog.step()
    assert request.await_count==2
    rows=database.execute("SELECT kind,text,note,meta,topic_id FROM action_journal WHERE kind IN ('search_memory','mute_chat') ORDER BY id").fetchall()
    assert [tuple(r) for r in rows]==[('search_memory','','','{}','3'),('mute_chat','','','{}','3')]
    assert 'заглушила уведомления группы' in action_journal.get_journal_context().lower()
    assert 'canary' not in action_journal.get_journal_context()


async def test_recall_revoked_while_activity_writer_awaits(reading,bot,database,originals,monkeypatch):
    from core import action_journal
    event=originals(6,'synthetic-recall-canary')
    chunk=database.execute('SELECT chunk_id FROM group_message_meta WHERE chat_id=? AND message_id=?',(event.key.chat_id,event.message_id)).fetchone()[0]
    monkeypatch.setattr(bot.groups.dialog.recall,'find',AsyncMock(return_value=[('message',chunk,{'text':'synthetic-recall-canary'})]))
    async def revoke(*args,**kwargs):
        with database:
            inbox.remove(database,event.key.chat_id,event.message_id)
    monkeypatch.setattr(action_journal,'record_activity_async',revoke)
    request=AsyncMock(return_value={'tool_calls':[{'type':'function','function':{'name':'search_memory','arguments':'{"source":"messages","query":"canary"}'}}]})
    monkeypatch.setattr(models,'complete',request)
    await bot.groups.dialog.step()
    assert request.await_count>=1
    assert all('synthetic-recall-canary' not in str(call.args[0]) for call in request.await_args_list[1:])
