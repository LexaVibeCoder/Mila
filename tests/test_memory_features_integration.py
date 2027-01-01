"""Synthetic end-to-end lineage across daytime and nighttime memory layers."""
from contextlib import closing
from unittest.mock import AsyncMock

from core import action_journal, db, presence
from core.diary import manager as diary
from core.memory import eternal, originals, session_memory, source_trace
from core.memory.message_archive import record_message
from core.tools.executor import ToolExecutor


async def test_shared_visit_memory_reaches_diary_and_eternal_then_revokes_everywhere(sleep_env, monkeypatch):
    from core.sleep import manager, processes

    for chat in ('101', '202'):
        db.ensure_chat_exists(chat, 'Peer ' + chat)
    presence.enter_dialog('101')
    gen = presence.get_presence()['generation']
    cid = record_message('101', 'Я пришлю alphaexample.', role='assistant',
                         user_id='99', telegram_message_id=7)
    action_journal.record_private_delivery('101', 7, 'dialog', activity_generation=gen)
    presence.enter_rest()
    result = session_memory.Extraction(changes=[session_memory.Change(
        action='add', text='Прислать alphaexample', evidence=['m1'])])
    extractor = AsyncMock(return_value=result)
    assert await session_memory.process_once(extractor)
    assert extractor.await_count == 1

    # The same private source enters the journal and active obligations via
    # distinct representations, but one source trace and one extraction.
    trace = {}
    token = source_trace.active.set(trace)
    try:
        assert 'Я пришлю alphaexample' in action_journal.get_journal_context(
            target_chat='202', include_dialogue=True)
        assert 'Прислать alphaexample' in session_memory.private_context('202')
        note = diary.add_diary_entry('Мне запомнился alphaexample.', require_trace=True)['entry_id']
    finally:
        source_trace.active.reset(token)
    assert trace == {cid: ['101', 0]}
    assert 'alphaexample' not in action_journal.get_journal_context(target_chat='-10', target_topic='3',
                                                                    include_dialogue=True, grants=[])

    # Real verified nighttime publication, with only model requests mocked.
    async def request(client, label, **kwargs):
        if label.startswith('Проверка'):
            return {'tool_calls': [sleep_env.call('approve_changes')]}
        return {'tool_calls': [sleep_env.call('add_memory_chunk', title='alphaexample',
                    content_md='Мне запомнился alphaexample.', importance=.8, source_ids=[note])]}
    monkeypatch.setattr(processes, '_create_night_llm', object)
    monkeypatch.setattr(processes, '_create_verifier_llm', object)
    monkeypatch.setattr(processes, '_night_request', request)
    sid = sleep_env.begin_sleep()
    assert (await processes.process_diary_analysis(sid))[0]
    assert await manager.commit_all(sid)
    assert not sleep_env.diary_count()
    trace2 = {}
    token = source_trace.active.set(trace2)
    try:
        assert eternal.search_autobiography('alphaexample')[0]['kind'] == 'eternal'
    finally:
        source_trace.active.reset(token)
    assert trace2 == trace
    sandbox = ToolExecutor(None, None, 'test-user', 'test-chat', sandbox=True)
    assert not (await sandbox._handle_search_memory({'source':'eternal','query':'alphaexample'}))['results']

    # The canonical original's real revoke path invalidates all three derived
    # views and the trace of an already-created draft, without touching others.
    originals.mutate('101', 7)
    assert not eternal.search_autobiography('alphaexample')
    assert 'alphaexample' not in session_memory.private_context('202')
    assert 'alphaexample' not in action_journal.get_journal_context(target_chat='202', include_dialogue=True)
    with closing(db.get_conn()) as conn:
        assert not source_trace.valid(conn, trace2)
