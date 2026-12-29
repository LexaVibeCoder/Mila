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
        return {'tool_calls': [{'type':'function', 'function': {'name':'enter_dialog', 'arguments':json.dumps({'chat_alias':alias,'note':'alpha intent'})}}]}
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


async def test_proactive_selection_opens_exact_group_without_private_delivery(invitation, bot, database, monkeypatch):
    from core import presence
    # Existing verified row, not a pending invitation; no fabricated Telegram message.
    notice = bot.groups.notices.take()
    bot.groups.notices.finish(notice, 'silence')
    configure_group('-10', invitation.policy.options.model_copy(update={'initiative':True}))
    # Admission and the snapshot remain synthetic.
    calls=[]
    class FakeLLM:
        default_temperature=0.7
        async def generate(self,**kwargs):
            calls.append(kwargs)
            tool=SimpleNamespace(function=SimpleNamespace(name='enter_group',arguments=json.dumps({'chat_alias':'alpha','topic_alias':'topic','note':'alpha intent'})))
            return {'thoughts':'','tool_calls':[tool],'finish_reason':'tool_calls'}
    monkeypatch.setattr(ThinkPipeline,'main_llm',property(lambda self:FakeLLM()))
    monkeypatch.setattr(persona,'get_today_diary_context',lambda:'')
    pipeline=ThinkPipeline(None,None,'proactive','proactive')
    pipeline.group_controller=bot.groups
    monkeypatch.setattr(pipeline,'_attach_media',lambda messages,*a,**k:messages)
    bot.pipeline=pipeline
    turn=TurnContext('turn-self','proactive','proactive',presence=presence.get_presence(),proactive=True)
    async with bot.messages.turn_lock:
        events=[event async for event in pipeline._run_stream('',[],None,turn=turn,enable_peek=True,proactive_block='simple synthetic initiative')]
    assert len(calls)==1
    assert any(t['function']['name']=='enter_group' for t in calls[0]['tools'])
    assert focus.active() and focus.active().key==invitation.policy.key
    assert turn.resolve_target() is None
    assert events[-1]['kind']=='silence'
    data=context.build(database,focus.active(),focus.active().entry_seq,bot.me)
    assert not data.new and not any(json.loads(m['content']).get('invitation') for m in data.messages[1:] if m['role']=='user')
    assert 'line-7' in str(data.messages)
    prepared = await context.prepare(bot.groups, focus.active(), focus.active().entry_seq)
    assert json.loads(prepared.messages[1]['content'])['entry_note'] == 'alpha intent'


@pytest.fixture
def autonomous(invitation, bot, database):
    from core.groups import selection
    notice=bot.groups.notices.take()
    bot.groups.notices.finish(notice,'silence')
    configure_group('-10',invitation.policy.options.model_copy(update={'initiative':True}))
    choice=selection.choose(selection.selectable(),'alpha')
    assert choice
    return choice


@pytest.mark.parametrize('denial',['off','shadow','muted','boundary','no-main','initiative-off','budget','send-cap','provider-pause','external-off'])
async def test_proactive_selection_respects_policy(autonomous, bot, database, runtime, denial):
    from core.groups import selection
    from core.groups.queue import focus_snapshot
    options=autonomous.policy.options
    if denial=='off' or denial=='shadow':
        configure_group('-10', options.model_copy(update={'mode':denial}))
    elif denial=='muted':
        configure_group('-10', options.model_copy(update={'mute_until':time.time()+60}))
    elif denial=='boundary':
        with database:
            database.execute("INSERT INTO group_boundaries VALUES('-10','3',?)",(time.time(),))
    elif denial=='no-main':
        configure_group('-10',options.model_copy(update={'providers':['liquid']}))
    elif denial=='initiative-off':
        configure_group('-10',options.model_copy(update={'initiative':False}))
    elif denial=='budget':
        configure_group('-10',options.model_copy(update={'limits':options.limits.model_copy(update={'main':0})}))
    elif denial=='send-cap':
        configure_group('-10',options.model_copy(update={'sends_per_minute':0}))
    elif denial=='provider-pause':
        with database:
            database.execute("INSERT INTO group_provider_pause(provider,until) VALUES('main',?)",(time.time()+60,))
    elif denial=='external-off':
        runtime.set_group_defaults({'mode':'active','external':False})
    assert not selection.selectable()
    async with bot.messages.turn_lock:
        assert await bot.groups.enter_selected(autonomous,focus_snapshot(),dict(bot.messages._revisions)) is None
    assert focus.active() is None
    assert database.execute('SELECT count(*) FROM group_visits').fetchone()[0]==0


@pytest.mark.parametrize('race',['route-closed','wrong-topic','wrong-identity','not-writable','policy-changed','focus-changed','fresh-group-line','direct-notice','private-revision','sleep'])
async def test_autonomous_route_revalidation(autonomous, bot, database, monkeypatch, race):
    from core import presence
    from core.events import GroupEvent
    from core.groups import roster, inbox
    from core.groups.attention import Signal
    from core.groups.queue import focus_snapshot
    from core.sleep import state
    key=autonomous.policy.key
    route=GroupRoute(key,'forum','77','alpha','topic',True)
    expected=focus_snapshot()
    revisions=dict(bot.messages._revisions)
    async def resolve(client, requested):
        assert requested==key
        if race=='route-closed': return None
        if race=='wrong-topic': return GroupRoute(ConversationKey('-10','9'),'forum','77','alpha','other',True)
        if race=='wrong-identity': return GroupRoute(key,'forum','78','alpha','topic',True)
        if race=='not-writable': return GroupRoute(key,'forum','77','alpha','topic',False)
        if race=='policy-changed': configure_group('-10',autonomous.policy.options.model_copy(update={'initiative':False}))
        if race=='focus-changed':
            db.ensure_chat_exists('201','private');presence.enter_dialog('201','private',journal=False)
        if race in ('fresh-group-line','direct-notice'):
            with database:
                fresh=inbox.accept(database,GroupEvent(key,'8','101',int(time.time()),'fresh',mentions=('42',)))
            if race=='direct-notice':
                bot.groups.notices.enqueue(Signal(autonomous.policy,route,fresh,'mention'))
        if race=='private-revision': bot.messages._revisions['201']=1
        if race=='sleep': state.set_state(state.SleepState.SLEEPING, session_id='night')
        return route
    monkeypatch.setattr(roster,'resolve_route',resolve)
    async with bot.messages.turn_lock:
        assert await bot.groups.enter_selected(autonomous,expected,revisions) is None
    assert focus.active() is None
    assert database.execute('SELECT count(*) FROM group_visits').fetchone()[0]==0


async def test_forum_choice_is_explicit_and_never_uses_private_alias(autonomous, bot, database, monkeypatch):
    from core.events import GroupEvent
    from core.groups import selection, roster, inbox
    from core.groups.queue import focus_snapshot
    key=ConversationKey('-10','9')
    with database:
        bind_route(database,GroupRoute(key,'forum','77','alpha','topic',True))
        inbox.accept(database,GroupEvent(key,'9','101',int(time.time()),'other-topic'))
    configure_group('-10',autonomous.policy.options.model_copy(update={'topics':['3','9']}))
    offers=selection.selectable()
    assert [c.topic for c in offers['alpha']]==['topic','topic-2']
    assert selection.choose(offers,'alpha') is None
    assert selection.choose(offers,'alpha','9') is None
    assert selection.choose(offers,'other','topic') is None
    chosen=selection.choose(offers,'alpha','topic-2')
    assert chosen.policy.key==key
    monkeypatch.setattr(roster,'resolve_route',AsyncMock(return_value=GroupRoute(key,'forum','77','alpha','topic',True)))
    async with bot.messages.turn_lock:
        visit=await bot.groups.enter_selected(chosen,focus_snapshot(),dict(bot.messages._revisions))
        assert visit and visit.key==key
        assert await bot.groups.enter_selected(chosen,focus_snapshot(),dict(bot.messages._revisions)) is None
    data=context.build(database,visit,visit.entry_seq,bot.me)
    assert 'other-topic' in str(data.messages) and 'line-7' not in str(data.messages)
    assert not data.new
    focus.leave(visit.generation,'enter_rest')
    assert selection.choose(selection.selectable(),'alpha','topic-2') is None or all(c.policy.key!=key for c in selection.selectable()['alpha'])


async def test_group_handoff_uses_group_reader_and_journal(autonomous, bot, database, monkeypatch):
    from core.groups import models, roster
    from core.groups.queue import focus_snapshot
    key=autonomous.policy.key
    route=GroupRoute(key,'forum','77','alpha','topic',True)
    monkeypatch.setattr(roster,'resolve_route',AsyncMock(return_value=route))
    async with bot.messages.turn_lock:
        visit=await bot.groups.enter_selected(autonomous,focus_snapshot(),dict(bot.messages._revisions))
    assert visit
    generated=AsyncMock(return_value={'content':'my own thought'})
    monkeypatch.setattr(models,'complete',generated)
    bot.mark_group_read=AsyncMock(return_value=True)
    from core import delivery
    sent=AsyncMock(return_value='confirmed')
    monkeypatch.setattr(delivery,'deliver_group',sent)
    assert await bot.groups.dialog.step()==0
    assert generated.await_count==1 and sent.await_count==1
    messages,tools,_=generated.await_args.args
    assert 'Группа · alpha' in str(messages) and 'line-7' in str(messages)
    assert 'invitation' not in json.loads(messages[-1]['content'])
    assert not any(t['function']['name']=='reply_in_group' for t in tools)
    plan=sent.await_args.args[1]
    assert plan.key==key and not plan.parent and plan.via=='dialog'
    assert database.execute('SELECT count(*) FROM group_turn_details').fetchone()[0]==1
    assert focus.active().seen_seq==visit.entry_seq
    assert await bot.groups.dialog.step() is None
    assert generated.await_count==1


async def test_sandbox_does_not_offer_live_groups(autonomous,bot,database,monkeypatch):
    from core import presence
    calls=[]
    class FakeLLM:
        default_temperature=.7
        async def generate(self,**kwargs):
            calls.append(kwargs)
            return {'thoughts':'','tool_calls':[],'finish_reason':'stop'}
    monkeypatch.setattr(ThinkPipeline,'main_llm',property(lambda self:FakeLLM()))
    pipeline=ThinkPipeline(None,None,'synthetic','test')
    pipeline.group_controller=bot.groups
    monkeypatch.setattr(pipeline,'_attach_media',lambda messages,*a,**k:messages)
    turn=TurnContext('test','test','synthetic',presence={'state':'rest'},proactive=True)
    _=[event async for event in pipeline._run_stream('',[],None,turn=turn,enable_peek=True,
                                                     proactive_block='synthetic',sandbox=True)]
    assert all(t['function']['name']!='enter_group' for t in calls[0]['tools'])
    assert 'Группа · alpha' not in calls[0]['system_prompt']
    assert focus.active() is None


async def test_own_outgoing_does_not_reopen_group(autonomous, bot, database, monkeypatch):
    from core.events import GroupEvent
    from core.groups import selection, roster, inbox
    from core.groups.queue import focus_snapshot
    key=autonomous.policy.key
    monkeypatch.setattr(roster,'resolve_route',AsyncMock(return_value=GroupRoute(key,'forum','77','alpha','topic',True)))
    async with bot.messages.turn_lock:
        visit=await bot.groups.enter_selected(autonomous,focus_snapshot(),dict(bot.messages._revisions))
    assert visit
    focus.leave(visit.generation,'enter_rest')
    with database:
        inbox.accept(database,GroupEvent(key,'8','42',int(time.time()),'own',author_kind='self',outgoing=True))
    assert not selection.selectable()
    with database:
        inbox.accept(database,GroupEvent(key,'9','101',int(time.time()),'forwarded',forwarded=True))
    assert not selection.selectable()
    with database:
        inbox.accept(database,GroupEvent(key,'7','101',123,'edited old message',version=1))
    assert not selection.selectable()  # a correction is not a new original
    ended = database.execute('SELECT ended FROM group_visits WHERE generation=?',(visit.generation,)).fetchone()[0]
    assert selection.entry_available(database, visit.policy, now=ended+selection.REENTRY_COOLDOWN)
    with database:
        inbox.accept(database,GroupEvent(key,'10','101',int(time.time()),'new human'))
    assert selection.choose(selection.selectable(),'alpha').policy.key==key


async def test_proactive_scheduler_can_choose_only_group(autonomous, bot, database, monkeypatch):
    import core.proactive as proactive
    calls=[]
    class FakeLLM:
        default_temperature=.7
        async def generate(self,**kwargs):
            calls.append(kwargs)
            tool=SimpleNamespace(function=SimpleNamespace(name='enter_group',arguments=json.dumps({'chat_alias':'alpha','topic_alias':'topic','note':'alpha intent'})))
            return {'thoughts':'','tool_calls':[tool],'finish_reason':'tool_calls'}
    assert not db.get_chats_by_last_activity()
    monkeypatch.setattr(ThinkPipeline,'main_llm',property(lambda self:FakeLLM()))
    monkeypatch.setattr(persona,'get_today_diary_context',lambda:'')
    monkeypatch.setattr(proactive,'_save_proactive_log',AsyncMock())
    pipeline=ThinkPipeline(None,None,'proactive','proactive')
    pipeline.group_controller=bot.groups
    monkeypatch.setattr(pipeline,'_attach_media',lambda messages,*a,**k:messages)
    bot.pipeline=pipeline
    result=await proactive.run_proactive_turn(bot)
    assert result['success'] and not result['reply_texts']
    assert focus.active() and focus.active().key==autonomous.policy.key
    assert len(calls)==1
    assert any(a['type']=='enter_group' and a['status']=='switched' for a in result['actions'])
    assert calls[0]['system_prompt'].count('Группа · alpha')==1


async def test_empty_human_event_does_not_reopen_group(autonomous, bot, database, monkeypatch):
    from core.events import GroupEvent
    from core.groups import selection, roster, inbox
    from core.groups.queue import focus_snapshot
    key=autonomous.policy.key
    monkeypatch.setattr(roster,'resolve_route',AsyncMock(return_value=GroupRoute(key,'forum','77','alpha','topic',True)))
    async with bot.messages.turn_lock:
        visit=await bot.groups.enter_selected(autonomous,focus_snapshot(),dict(bot.messages._revisions))
    assert visit
    focus.leave(visit.generation,'enter_rest')
    with database:
        inbox.accept(database,GroupEvent(key,'8','101',int(time.time()),''))
    assert not selection.selectable()


async def test_mixed_group_and_private_actions_never_execute(autonomous, bot, database, monkeypatch):
    from core import presence
    db.ensure_chat_exists('201','private')
    class FakeLLM:
        default_temperature=.7
        async def generate(self,**kwargs):
            tools=[SimpleNamespace(function=SimpleNamespace(name=name,arguments=json.dumps(args)))
                   for name,args in [('send_message',{'chat_alias':'private','text':'synthetic'}),
                                     ('enter_group',{'chat_alias':'alpha','topic_alias':'topic','note':'alpha intent'})]]
            return {'thoughts':'','tool_calls':tools,'finish_reason':'tool_calls'}
    pipeline=ThinkPipeline(None,None,'proactive','proactive')
    pipeline.group_controller=bot.groups
    monkeypatch.setattr(ThinkPipeline,'main_llm',property(lambda self:FakeLLM()))
    monkeypatch.setattr(pipeline,'_attach_media',lambda messages,*a,**k:messages)
    execute=AsyncMock();monkeypatch.setattr(pipeline,'_execute_single_action',execute)
    turn=TurnContext('turn-self','proactive','proactive',presence=presence.get_presence(),proactive=True)
    async with bot.messages.turn_lock:
        events=[event async for event in pipeline._run_stream('',[],None,turn=turn,enable_peek=True,proactive_block='synthetic')]
    execute.assert_not_awaited()
    assert events[-1]=={'kind':'silence','reason':'conflicting group actions'}
    assert focus.active() is None


@pytest.fixture
def empty_allowed_group(enabled, database):
    # Six Unicode/ZWJ/variation-selector glyphs; only the permanent alias
    # is actionable, not a title or a normalization of a competing title.
    key = ConversationKey('-20', '0')
    route = GroupRoute(key, 'basic_group', '2020', '🦊 Кот 👩‍💻 ❤️ 🚀', '', True)
    with database:
        bind_route(database, route)
    configure_group(key.chat_id, GroupOptions(mode='active', topics=['0'], providers=['main'], initiative=True))
    return route


async def test_active_private_dialog_can_handoff_to_empty_group(empty_allowed_group, bot, database, monkeypatch):
    from core import presence
    from core.groups import selection, roster
    route = empty_allowed_group
    # Similar displayed title stays a distinct exact permanent alias.
    other = GroupRoute(ConversationKey('-21'), 'basic_group', '2021', '🐱 Кот ❤️')
    with database:
        bind_route(database, other)
    assert db.get_chat_alias(route.key.chat_id) == 'кот'
    assert db.get_chat_alias(other.key.chat_id) == 'кот-2'
    assert selection.choose(selection.selectable(), route.title) is None
    assert selection.choose(selection.selectable(), 'кот-2') is None  # not enabled
    configure_group(other.key.chat_id, GroupOptions(mode='active', topics=['0'], providers=['main'], initiative=True))
    choices = selection.selectable()
    assert selection.choose(choices, 'кот').policy.key == route.key
    assert selection.choose(choices, 'кот-2').policy.key == other.key
    assert selection.choose(choices, 'Кот') is None  # no ambiguous title normalization
    assert db.resolve_chat_alias('кот') is None                    # private resolver unchanged
    db.ensure_chat_exists('201', 'Private Alice')
    before = presence.enter_dialog('201', 'Private Alice')
    monkeypatch.setattr(roster, 'resolve_route', AsyncMock(return_value=route))
    calls = []
    class FakeLLM:
        default_temperature = .7
        async def generate(self, **kwargs):
            calls.append(kwargs)
            tool = SimpleNamespace(function=SimpleNamespace(name='enter_group', arguments=json.dumps({'chat_alias':'кот','note':'  alpha intent  '})))
            return {'thoughts':'PRIVATE-CANARY', 'tool_calls':[tool], 'finish_reason':'tool_calls'}
    monkeypatch.setattr(ThinkPipeline, 'main_llm', property(lambda self: FakeLLM()))
    monkeypatch.setattr(persona, 'get_today_diary_context', lambda: '')
    pipeline = ThinkPipeline(None, None, '201', '201')
    pipeline.group_controller = bot.groups
    monkeypatch.setattr(pipeline, '_attach_media', lambda messages, *a, **k: messages)
    turn = TurnContext('private-switch','201','201',presence=before)
    from core.delivery import DeliveryResult
    async def prelude(texts,target):
        assert target=='201' and turn.presence==before
        return DeliveryResult(True,target,len(texts))
    async with bot.messages.turn_lock:
        events = [event async for event in pipeline._run_stream('PRIVATE-CANARY', [{'role':'user','content':'PRIVATE-CANARY'}], None,
                                                               turn=turn,deliver_prelude=prelude)]
    assert len(calls) == 1
    assert any(t['function']['name']=='enter_group' for t in calls[0]['tools'])
    assert 'Группа · кот' in calls[0]['system_prompt']
    visit = focus.active()
    assert visit and visit.key == route.key and visit.generation == before['generation']+1
    assert turn.resolve_target() is None and turn.presence['focus_topic_id']=='0'
    assert events[-1] == {'kind':'silence','reason':'group handoff'}
    assert not any(e['kind'].startswith('reply') for e in events)
    group = context.build(database, visit, 0, bot.me, memory={'journal':'PRIVATE-CANARY'})
    packet = json.loads(group.messages[1]['content'])
    assert 'Доступных реплик пока нет' in packet['entry']
    assert group.new == group.seen == () and not group.labels
    assert 'PRIVATE-CANARY' not in str(group.messages)
    prepared = await context.prepare(bot.groups, visit, 0)
    assert json.loads(prepared.messages[1]['content'])['entry_note'] == 'alpha intent'
    from dataclasses import replace
    assert not bot.groups.dialog.entry_note(replace(visit, generation=visit.generation+1))
    assert not bot.groups.dialog.entry_note(replace(visit, initial_done=True))
    assert bot.groups.dialog.entry_note(visit) == 'alpha intent'
    assert 'PRIVATE-CANARY' not in str(prepared.messages)
    assert 'alpha intent' not in prepared.messages[0]['content']
    assert 'alpha intent' not in str([e for e in events if e['kind'] != 'llm'])
    assert 'alpha intent' not in str(presence.get_presence())
    from core.groups import audit
    assert 'alpha intent' not in str(audit._trace_message(prepared.messages[1]))


def test_entry_note_required_for_both_group_tools(autonomous):
    from core.groups import selection
    from core.tools.executor import private_action_error

    group_tools = selection.tools({autonomous.alias: [autonomous]})
    notice_tools = notification_tools(autonomous.alias, writable=True)
    for tools in (group_tools, notice_tools):
        schema = tools[0]['function']['parameters']
        assert 'note' in schema['required']
        assert schema['properties']['note']['description']
    for value in (None, '', '  ', 7, 'a' * 241):
        args = {'chat_alias': autonomous.alias}
        if value is not None:
            args['note'] = value
        assert private_action_error('enter_group', args, group_tools)
        call = {'type':'function','function':{'name':'enter_dialog','arguments':json.dumps(args)}}
        assert single_action({'tool_calls':[call]}, notice_tools)[0] == 'invalid_arguments'


async def test_empty_group_initial_turn_commits_once(empty_allowed_group, bot, database, monkeypatch):
    from core.groups import selection, roster, freshness
    from core.groups.queue import focus_snapshot
    from core.delivery import TurnContext, _permitted
    route = empty_allowed_group
    choice = selection.choose(selection.selectable(),'кот')
    assert choice and choice.through == 0
    monkeypatch.setattr(roster,'resolve_route',AsyncMock(return_value=route))
    monkeypatch.setattr(bot,'mark_group_read',AsyncMock(return_value=False))
    async with bot.messages.turn_lock:
        visit = await bot.groups.enter_selected(choice,focus_snapshot(),dict(bot.messages._revisions))
    assert visit and visit.initial and visit.entry_seq == visit.seen_seq == 0
    generate = AsyncMock(return_value=('silence',{}))
    monkeypatch.setattr(bot.groups.dialog,'generate',generate)
    assert await bot.groups.dialog.step() == 0
    current = focus.active()
    assert current and current.initial_done and not current.initial and current.seen_seq == 0
    assert await bot.groups.dialog.step() is None
    assert generate.await_count == 1
    assert database.execute('SELECT count(*) FROM group_inbox WHERE chat_id=?',(route.key.chat_id,)).fetchone()[0]==0
    assert database.execute("SELECT 1 FROM group_log WHERE chat_id=? AND stage='turn' AND reason='silence'",(route.key.chat_id,)).fetchone()
    # The initial general message grant is not fabricated as a reply to a caller.
    shown = generate.await_args.args[0]
    plan = TurnContext.for_group(shown, route).group_plan('plain_text',{'text':'synthetic general message'})
    assert plan and not plan.parent and _permitted(bot.groups,plan) and freshness.conflict(database,plan,bot.me) is None
    focus.leave(current.generation,'enter_rest')
    assert selection.choose(selection.selectable(),'кот') is None
    ended = database.execute('SELECT ended FROM group_visits WHERE generation=?',(current.generation,)).fetchone()[0]
    assert selection.entry_available(database, current.policy,now=ended+selection.REENTRY_COOLDOWN)


async def test_private_switch_rechecks_focus_and_guard(empty_allowed_group, bot, database, monkeypatch):
    from core import presence
    from core.groups import selection, roster
    from core.groups.queue import focus_snapshot
    route = empty_allowed_group
    choice = selection.choose(selection.selectable(),'кот')
    db.ensure_chat_exists('201','Private Alice')
    db.ensure_chat_exists('202','Private Bob')
    presence.enter_dialog('201')
    initial = focus_snapshot()
    async def switched(*args):
        presence.enter_dialog('202')
        return route
    monkeypatch.setattr(roster,'resolve_route',switched)
    async with bot.messages.turn_lock:
        assert await bot.groups.enter_selected(choice,initial,dict(bot.messages._revisions),from_private=True) is None
    assert not focus.active() and focus_snapshot()[0]=='202'
    allowed = {'ok': True}
    before = focus_snapshot()
    async def revoked(*args):
        allowed['ok'] = False
        return route
    monkeypatch.setattr(roster, 'resolve_route', revoked)
    async with bot.messages.turn_lock:
        assert await bot.groups.enter_selected(choice,before,dict(bot.messages._revisions),from_private=True,
                                               guard=lambda: allowed['ok']) is None
    assert focus_snapshot() == before and not focus.active()
