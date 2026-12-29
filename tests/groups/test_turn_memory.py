"""One persona and bounded daily records on every conversational path."""
import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from tiktoken import registry

from config import settings
from core.events import GroupEvent, GroupRoute
from core.groups import context, focus, inbox
from core.groups.attention import Signal
from core.groups.tokens import count, encoded
from core.llm import persona
from core.llm.turn_memory import notice_messages, trim_private_history, with_memory


@pytest.fixture
def daily(monkeypatch):
    memory = {"journal": "journal-marker", "diary": "diary-marker"}
    monkeypatch.setattr(persona, "get_today_diary_context", lambda: memory["diary"])
    monkeypatch.setattr(persona, "get_journal_context", lambda **kwargs: memory["journal"])
    monkeypatch.setattr(persona, "now_local", lambda: datetime(2026, 1, 1, 12, 34))
    monkeypatch.setattr(persona, "get_needs_tracker", lambda: SimpleNamespace(
        get_needs_summary=lambda: "fatigue-marker social-marker boredom-marker"))
    return memory


@pytest.mark.parametrize("reason", ["mention", "quiet_initiative", "morning", "private"])
def test_same_persona_and_state_for_all_notifications(reason, daily, database, runtime):
    modes = ("groups/private_notice",) if reason == "private" else ("groups/notice", "groups/grounding")
    activity={}
    messages = notice_messages(persona.build_acting_prompt(*modes,activity_out=activity), {"reason": reason}, [], private=reason=="private",activity=activity["self_activity"])
    system = messages[0]["content"]
    assert messages[1]["role"] == "user"
    packet=json.loads(messages[1]["content"])
    assert packet.get("private_memory") == ({"diary":daily["diary"]} if reason=="private" else None)
    assert "self_activity" not in packet and daily["journal"] in system and daily["diary"] not in system
    private_data = {}
    private = persona.build_main_llm_system_prompt(
        "user-1", presence={"state": "dialog"}, session_incoming_count=1,
        include_portraits=False, memory_out=private_data)
    assert private_data == {"diary":daily["diary"]}
    for prompt in (private, system):
        assert prompt.startswith(persona._get_static_prompt_prefix())
        assert "12:34" in prompt
        assert "fatigue-marker social-marker boredom-marker" in prompt
    assert persona.load_prompt("diary/guide") in private
    assert persona.load_prompt("diary/guide") not in system


def test_private_memory_evicts_old_history_first(daily):
    history = [{"role": "assistant", "content": "old " * 600},
               {"role": "user", "content": "line-1"},
               {"role": "user", "content": "line-2"}]
    result = trim_private_history(history, daily, 1, 200)
    assert result[1:] == history[1:]
    assert json.loads(result[0]["content"])["private_memory"] == daily
    assert len(history) == 3


def test_group_memory_before_old_history(enabled, bot, database, daily, monkeypatch):
    monkeypatch.delitem(registry.ENCODINGS, "cl100k_base", raising=False)
    with database:
        for i in range(1, 7):
            inbox.accept(database, GroupEvent(enabled.key, str(i), "101", 100+i, "old-"*90))
        line = inbox.accept(database, GroupEvent(enabled.key, "7", "101", 110, "line-7", mentions=("42",)))
    route = GroupRoute(enabled.key, "forum", "77", "alpha", "topic", can_send=True)
    bot.groups.notify(Signal(enabled, route, line, "mention"))
    with database:
        database.execute("UPDATE group_notices SET ready=0")
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    system = persona.build_acting_prompt("groups/dialog", "groups/grounding")
    monkeypatch.setattr(settings, "MAX_CONTEXT_TOKENS", count(system) + 1152 + 850)
    daily["diary"] += "a" * 250
    data = context.build(database, visit, visit.entry_seq, bot.me)
    assert "line-7" in data.messages[-1]["content"]
    assert sum(count(m["content"]) for m in data.messages) < settings.MAX_CONTEXT_TOKENS
    assert "private_memory" not in json.loads(data.messages[1]["content"])
    assert daily["journal"] in data.messages[0]["content"] and daily["diary"] not in str(data.messages)
    assert "self_activity" not in json.loads(data.messages[1]["content"])
    assert "fatigue-marker social-marker boredom-marker" in data.messages[0]["content"]


def test_both_sources_survive_large_day_without_mutation():
    packet = {"text": "line-1"}
    memory = {key: ("old " * 5000) + "\nnew-" + key for key in ("journal", "diary")}
    result = with_memory(packet, memory, 150)
    assert count(encoded(result)) <= 150
    for key in memory:
        assert result["private_memory"][key].endswith("new-" + key)
        assert memory[key].startswith("old ")
    assert packet == {"text": "line-1"}


async def test_real_daily_records_and_cold_group_turn(invitation, bot, database, monkeypatch):
    from core import action_journal, db
    from core.diary import manager

    monkeypatch.delitem(registry.ENCODINGS, "cl100k_base", raising=False)
    monkeypatch.setattr(manager, "_sync_to_daily_file", lambda day: True)
    db.ensure_chat_exists("201", "peer-2")
    action_journal.record_send_message("201", "note-2", message_id="42")
    manager.add_diary_entry("event-1")
    manager.add_diary_entry("reflection-2", "reflection_entries")
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    data = await context.prepare(bot.groups, visit, visit.entry_seq, tools=bot.groups.dialog.tools)
    assert "private_memory" not in json.loads(data.messages[1]["content"])
    assert "отправила короткое сообщение по уведомлению" in data.messages[0]["content"].lower()
    assert "self_activity" not in json.loads(data.messages[1]["content"])
    assert "note-2" not in str(data.messages)
    assert "event-1" not in str(data.messages) and "reflection-2" not in str(data.messages)


@pytest.mark.parametrize('api_base',['http://127.0.0.1:9/v1','https://openrouter.ai/api/v1'])
async def test_actual_wire_roles_in_all_acting_contexts(database,invitation,bot,monkeypatch,api_base):
    from unittest.mock import AsyncMock
    from core import db,presence,action_journal
    from core.llm.client import LLMClient
    db.ensure_chat_exists('201','Other Peer')
    db.ensure_user_exists('201','Other Peer')
    presence.enter_dialog('201')
    visit=focus.enter(bot.groups,bot.groups.notices.take())
    group=await context.prepare(bot.groups,visit,visit.entry_seq,tools=bot.groups.dialog.tools)
    activity=action_journal.get_journal_context()
    assert 'other-peer' in activity and 'alpha / topic' in activity
    journal_before=persona._get_static_prompt_prefix()
    client=LLMClient(api_base=api_base)
    response=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(role='assistant',content=''),finish_reason='stop')])
    create=AsyncMock(return_value=response)
    monkeypatch.setattr(client.client.chat.completions,'create',create)
    async with client.client:
        await client.generate(group.messages)
        for mode in ('groups/notice','groups/private_notice'):
            packet={}
            system=persona.build_acting_prompt(mode,activity_out=packet)
            await client.generate(notice_messages(system,{'text':'live'},[],private=mode.endswith('private_notice'),activity=packet['self_activity']))
        for state in ('dialog','rest','working'):
            system=persona.build_main_llm_system_prompt('201',presence={'state':state,'focus_chat_id':'201' if state=='dialog' else None},journal_context=activity,include_portraits=False)
            await client.generate([{'role':'user','content':'live'}],system_prompt=system)
    assert len(create.await_args_list)==6
    for call in create.await_args_list:
        messages=call.kwargs['messages']; first=messages[0]
        assert first['role']=='system' and first['content'].count('<self_activity>')==1
        facts=action_journal.activity_content(first['content'])
        assert 'личка="other-peer"' in facts and 'группа="alpha / topic"' in facts
        assert not any('self_activity' in str(m.get('content')) for m in messages[1:])
    assert '<self_activity>' not in journal_before and persona._get_static_prompt_prefix()==journal_before
    # The group API adapter constructs its own HTTP payload (no LLMClient wrapper).
    import httpx
    from core.groups import models
    from Mila_observatory.runtime import runtime_config
    config=runtime_config.get('llm',{})
    monkeypatch.setattr(runtime_config,'get',lambda key,*args: {**config,'provider':'api','api_base':api_base} if key=='llm' else None)
    request=httpx.Request('POST',api_base+'/chat/completions')
    http=SimpleNamespace(post=AsyncMock(return_value=httpx.Response(200,request=request,json={'choices':[{'finish_reason':'stop','message':{'content':''}}]})))
    await models.complete(group.messages,[],lambda _:None,client=http)
    wire=http.post.await_args.kwargs['json']['messages']
    assert wire[0]['role']=='system' and wire[0]['content'].count('<self_activity>')==1
    assert 'личка="other-peer"' in action_journal.activity_content(wire[0]['content'])
    assert not any('self_activity' in str(m.get('content')) for m in wire[1:])
