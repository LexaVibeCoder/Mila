"""Stable visible labels are not group routing grants."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import time

import pytest
from core import db
from core.delivery import TurnContext
from core.events import ConversationKey, GroupRoute
from core.groups import context, dispatch, focus
from core.groups.policy import GroupOptions, configure_group
from core.groups.schema import bind_route
from core.llm import persona
from core.pipeline import ThinkPipeline
from core.tools.executor import ToolExecutor, notification_tools, single_action


def test_bound_group_alias_is_stable_and_globally_unique(database):
    db.ensure_chat_exists('10001', 'Группа')
    key = ConversationKey('-20')
    with database:
        bind_route(database, GroupRoute(key, 'basic_group', '22', 'Группа'))
    row = database.execute('SELECT alias FROM chat_aliases WHERE chat_id=?', (key.chat_id,)).fetchone()
    assert row and row[0] == 'группа-2'
    with database:
        bind_route(database, GroupRoute(key, 'basic_group', '22', 'Новое название'))
    assert db.get_chat_alias(key.chat_id) == 'группа-2'
    assert db.resolve_chat_alias('группа-2') is None


def test_notification_label_and_scoped_route_are_distinct(invitation, bot, database):
    notice = bot.groups.notices.take()
    _, packet = dispatch.preview(bot.groups, notice, dispatch.activity())
    assert packet['chat_label'] == 'Группа · alpha'
    assert packet['chat_alias'] == notice.alias and notice.alias != 'alpha'
    tools = notification_tools(notice.alias, writable=True)
    def request(alias):
        return {'tool_calls': [{'type':'function', 'function': {'name':'enter_dialog', 'arguments':json.dumps({'chat_alias':alias})}}]}
    assert single_action(request('alpha'), tools)[0] == 'wrong_target'
    assert single_action(request(notice.alias), tools)[0] == 'enter_dialog'


def test_active_group_context_label_and_topic_are_retained(invitation, bot, database):
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    header = json.loads(context.build(database, visit, visit.entry_seq, bot.me).messages[1]['content'])
    assert header['chat_label'] == 'Группа · alpha'
    assert header['group'] == 'alpha' and header['topic'] == 'topic'


async def test_private_context_displays_only_permitted_group_metadata(enabled, database, runtime, monkeypatch):
    # One real (synthetic) private chat and an enabled forum. No Telegram activity.
    db.ensure_chat_exists('201', 'Private Alice')
    for i, status in enumerate(('off','shadow','muted','stopped','no-main','wrong-topic','unconfigured'), 20):
        cid = str(-i)
        with database:
            bind_route(database, GroupRoute(ConversationKey(cid, '3'), 'forum', str(i), status+'-marker','topic'))
        if status != 'unconfigured':
            options = GroupOptions(mode=status if status in ('off','shadow') else 'active',
                topics=['9'] if status == 'wrong-topic' else ['3'],
                providers=['liquid'] if status == 'no-main' else ['main'],
                mute_until=time.time()+180 if status == 'muted' else 0)
            configure_group(cid,options)
        if status == 'stopped':
            with database:
                database.execute('INSERT INTO group_boundaries(chat_id,topic_id,changed) VALUES(?,?,?)', (cid,'3',time.time()))
    # Additional topic in same group must not make a duplicate catalog entry.
    with database:
        bind_route(database, GroupRoute(ConversationKey('-10','5'), 'forum','77','alpha','other'))
    configure_group('-10', enabled.options.model_copy(update={'topics':['3','5']}))
    calls=[]
    class FakeLLM:
        default_temperature=0.7
        async def generate(self,**kwargs):
            calls.append(kwargs)
            return {'thoughts':'','tool_calls':[],'finish_reason':'stop'}
    monkeypatch.setattr(ThinkPipeline,'main_llm',property(lambda self:FakeLLM()))
    monkeypatch.setattr(persona,'get_today_diary_context',lambda:'')
    pipeline=ThinkPipeline(None,None,'201','201')
    monkeypatch.setattr(pipeline,'_attach_media',lambda messages,*a,**k:messages)
    turn=TurnContext('turn-1','201','201',presence={'state':'rest','chat_alias':'private-alice'})
    _=[event async for event in pipeline._run_stream('hello', [], None, turn=turn)]
    prompt=calls[0]['system_prompt']
    assert 'Личка · private-alice' in prompt
    assert prompt.count('Группа · alpha') == 1
    assert all(status+'-marker' not in prompt for status in ('off','shadow','muted','stopped','no-main','wrong-topic','unconfigured'))
    assert 'только для ориентации' in prompt
    assert db.resolve_chat_alias('alpha') is None
    assert ToolExecutor(None,None,'201','201')._resolve_target({'chat_alias':'alpha'})[0] is None
