"""Action journal: storage, compact rendering, and prompt placement."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import json

import pytest

import core.action_journal as journal
import core.db as db
import core.llm.persona as persona
import core.pipeline as pipeline_module
from core.delivery import TurnContext
from core.pipeline import ThinkPipeline


def _prev(state="rest", chat_id=None, name=None, updated_at=None):
    return {
        "state": state,
        "focus_chat_id": chat_id,
        "focus_user_name": name,
        "note": "",
        "updated_at": updated_at,
    }


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "mila.db"
    monkeypatch.setattr(db, "DB_PATH", str(path))
    db.init_db()
    db.ensure_chat_exists("10001", "Alpha")
    return path


def test_dialog_span_and_state_transition(database):
    t0 = datetime(2026, 11, 6, 15, 30, tzinfo=timezone.utc)
    prev = _prev(updated_at=(t0 - timedelta(minutes=21)).isoformat())

    line = journal.record_state_change(
        prev, "dialog", chat_id="10001", chat_name="Alpha",
        note="say hi", now=t0,
    )

    assert "Я открыла этот личный чат" in line
    assert "alpha" not in line and "say hi" not in line

    t1 = t0 + timedelta(minutes=21)
    journal.record_state_change(
        _prev("dialog", "10001", "Alpha", t0.isoformat()),
        "rest", note="tired", now=t1,
    )

    context = journal.get_journal_context(now=t1 + timedelta(minutes=1))
    assert '[06.11 15:30–15:51] личка="alpha" | Открыла чат' in context
    assert "[06.11 15:51–?] | Отдыхала." in context
    assert "tired" not in context and 'личка="alpha"' in context


def test_dialog_to_dialog_event_uses_previous_chat(database):
    db.ensure_chat_exists("10002", "Beta")
    t0 = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)
    prev = _prev("dialog", "10002", "Beta", (t0 - timedelta(minutes=21)).isoformat())

    line = journal.record_state_change(
        prev, "dialog", chat_id="10001", chat_name="Alpha", now=t0)

    assert "Я открыла этот личный чат" in line
    assert "alpha" not in line and "beta" not in line


def test_chat_label_keeps_alias_and_new_name(database):
    db.ensure_chat_exists("10002", "Beta")
    db.ensure_chat_exists("10002", "Gamma")  # alias stays "beta", name changes
    now = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)

    line = journal.record_state_change(
        _prev(), "dialog", chat_id="10002", chat_name="Gamma", now=now)

    assert "Я открыла этот личный чат" in line
    assert "beta" not in line and "Gamma" not in line


def test_same_state_is_not_journaled(database):
    now = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)
    prev = _prev(updated_at=(now - timedelta(minutes=5)).isoformat())

    assert journal.record_state_change(prev, "rest", now=now) is None
    assert journal.get_journal_context(now=now) == ""


def test_sleep_tail_crosses_midnight(database):
    sleep_start = datetime(2026, 11, 5, 23, 30, tzinfo=timezone.utc)
    wake = datetime(2026, 11, 6, 6, 40, tzinfo=timezone.utc)

    journal.record_sleep_start(420, _prev(), now=sleep_start)
    journal.record_sleep_wake(
        (wake - sleep_start).total_seconds(), now=wake)

    context = journal.get_journal_context(
        now=datetime(2026, 11, 6, 7, 0, tzinfo=timezone.utc))

    assert "[05.11 23:30–06.11 06:40] | Спала." in context
    assert "[06.11 06:40–?] | Проснулась. Отдыхала." in context


def test_send_message_text_is_truncated(database):
    now = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)
    journal.record_send_message("10001", "x" * 300, now=now,message_id="42")

    context = journal.get_journal_context(now=now)
    assert "отправила короткое сообщение по уведомлению" in context.lower()
    assert 'личка="alpha"' in context and "x"*10 not in context
    assert journal.get_journal_context(now=now,target_chat="10001")==context


@pytest.mark.asyncio
async def test_delivery_journals_all_confirmed_messages(database, monkeypatch):
    import core.delivery as delivery
    from unittest.mock import AsyncMock

    from pytdbot import types
    async def fake_send_text(client, chat_id, text, **kwargs):
        return types.Message(id=43,chat_id=chat_id,is_outgoing=True)

    async def fake_send_typing(client, chat_id):
        return None

    class _Indexer:
        def add_chunk(self, chat_id, user_id, content, **kwargs):
            db.ensure_chat_exists(chat_id)
            db.ensure_user_exists(user_id)
            return db.add_chunk(chat_id,user_id,content,**kwargs)

    monkeypatch.setattr(delivery, "send_text", fake_send_text)
    monkeypatch.setattr(delivery, "send_confirmed_prelude", AsyncMock(return_value=types.Message(id=42,chat_id=10001,is_outgoing=True)))
    monkeypatch.setattr(delivery, "send_typing", fake_send_typing)
    monkeypatch.setattr(delivery.random, "uniform", lambda a, b: 0)
    monkeypatch.setattr(delivery, "push_message", lambda *a, **k: None)
    mark_read = AsyncMock()
    monkeypatch.setattr(delivery, "mark_chat_read", mark_read)

    await delivery.deliver_messages(
        client=None, target="10001", bubbles=["hello"], my_user_id="me",
        indexer=_Indexer(), via="send_message_brush_off")
    await delivery.deliver_messages(
        client=None, target="10001", bubbles=["ordinary reply"],
        my_user_id="me", indexer=_Indexer(), via="bubbles")
    mark_read.assert_awaited_once_with(None, 10001)

    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT text,message_id FROM action_journal WHERE kind='send_message'").fetchall()
    finally:
        conn.close()

    assert [(r["text"],r["message_id"]) for r in rows] == [("","42"),("","43")]


def test_presence_transition_returns_fresh_event(database):
    from core.presence import enter_dialog, enter_rest

    enter_rest()
    result = enter_dialog("10001", "Alpha", "hello")

    assert "journal_event" in result
    assert "Я открыла этот личный чат" in result["journal_event"]
    assert 'личка="alpha"' in journal.get_journal_context() and "–сейчас" in journal.get_journal_context()


@pytest.mark.asyncio
async def test_presence_tool_returns_string_state(database):
    from core.tools.executor import ToolExecutor

    executor = ToolExecutor(None, None, "user-1", "10001")
    result = await executor.execute_action(
        {"action_type": "enter_rest", "params": {"note": "tired"}})

    assert result["state"] == "rest"
    assert result["presence"]["state"] == "rest"
    assert "journal_event" in result


def test_same_state_note_keeps_span_start(database):
    from core.presence import enter_dialog, get_presence

    enter_dialog("10001", "Alpha", "first")
    started = get_presence()["updated_at"]
    enter_dialog("10001", "Alpha", "second")
    again = get_presence()

    assert again["updated_at"] == started
    assert again["note"] == "second"


@pytest.mark.asyncio
async def test_pipeline_switch_to_rest_keeps_state_and_fresh_event(
        database, monkeypatch):
    from types import SimpleNamespace
    from core.presence import enter_dialog, get_presence

    calls = []

    class _FakeLLM:
        default_temperature = 0.7

        async def generate(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                tool = SimpleNamespace(function=SimpleNamespace(
                    name="enter_rest",
                    arguments=json.dumps({"note": "tired"}),
                ))
                return {"thoughts": "", "tool_calls": [tool],
                        "finish_reason": "tool_calls"}
            return {"thoughts": "", "tool_calls": None,
                    "finish_reason": "stop"}

    prompts = []

    def fake_prompt(*args, **kwargs):
        prompts.append(kwargs)
        return "system"

    monkeypatch.setattr(ThinkPipeline, "main_llm", property(lambda self: _FakeLLM()))
    monkeypatch.setattr(
        pipeline_module, "build_main_llm_system_prompt", fake_prompt)
    monkeypatch.setattr(
        pipeline_module, "get_needs_tracker",
        lambda: SimpleNamespace(apply_action_effect=lambda *a: None),
    )
    monkeypatch.setattr(pipeline_module, "_max_iterations", lambda: 3)

    enter_dialog("10001", "Alpha")
    pipeline = ThinkPipeline(None, None, "user-1", "10001")
    monkeypatch.setattr(
        pipeline, "_attach_media",
        lambda messages, media, default_chat_id=None: messages)
    turn = TurnContext(
        turn_id="turn-1", chat_id="10001", user_id="user-1",
        presence=get_presence())

    events = [e async for e in pipeline._run_stream(
        "hi", [], None, request_user_id="user-1",
        request_chat_id="10001", turn=turn)]

    assert prompts[1]["presence"]["state"] == "rest"
    action = next(e for e in events if e["kind"] == "action")
    assert action["action"]["state"] == "rest"
    last_message = calls[1]["messages"][-1]["content"]
    assert "[событие]" in last_message
    assert "Я закончила разговор и отдыхаю" in last_message


def test_prompt_puts_journal_between_state_and_diary(database, monkeypatch):
    monkeypatch.setattr(persona, "_get_static_prompt_prefix", lambda: "STATIC")
    monkeypatch.setattr(
        persona, "_get_profile_context",
        lambda *_: ("Alpha", "REL", "2026-11-06 12:00"),
    )
    monkeypatch.setattr(persona, "get_today_diary_context", lambda: "DIARY")
    monkeypatch.setattr(
        persona, "get_needs_tracker",
        lambda: SimpleNamespace(get_needs_summary=lambda: "NEEDS"),
    )
    monkeypatch.setattr(
        "core.presence.format_state_block", lambda **kwargs: "PRESENCE")

    prompt = persona.build_main_llm_system_prompt(
        "user-1", journal_context="JOURNAL")

    needs_at = prompt.index("## Твоё текущее состояние")
    journal_at = prompt.index("<self_activity>")
    assert needs_at < journal_at
    assert "JOURNAL" in prompt and "DIARY" not in prompt
    assert "self_activity" in prompt


@pytest.mark.parametrize('early',[False,True])
def test_exact_private_pending_ack_no_manual_or_failed(database, early):
    from core.tg_adapter import private_activity_capture,note_prelude_ack
    from pytdbot import types as td
    from core import presence
    presence.enter_dialog('10001')
    client=object()
    def message(mid, pending=False, chat=10001):
        return td.Message(id=mid,chat_id=chat,is_outgoing=True,
                          sending_state=td.MessageSendingStatePending() if pending else None)
    receipt=td.UpdateMessageSendSucceeded(message=message(7),old_message_id=-1)
    with private_activity_capture(client,10001,'bubbles') as activity:
        if early: note_prelude_ack(client,receipt)
        activity.capture(message(-1,pending=True))
        activity.capture(message(-2,pending=True))
        activity.capture(message(8))
    if not early: note_prelude_ack(client,receipt)
    note_prelude_ack(client,receipt) # replay inert
    note_prelude_ack(client,td.UpdateMessageSendSucceeded(message=message(99),old_message_id=-9)) # manual
    note_prelude_ack(client,td.UpdateMessageSendSucceeded(message=message(98),old_message_id=-2),failed=True)
    with db.get_conn() as conn:
        assert {r[0] for r in conn.execute("SELECT message_id FROM action_journal WHERE kind='send_message'")} == {'7','8'}
        assert not conn.execute('SELECT 1 FROM private_activity_pending').fetchone()
    assert 'Отправила 2 сообщения.' in journal.get_journal_context()


def test_pending_delete_readd_and_final_delete(database):
    from core.chat_deletion import delete_chat
    journal.record_private_delivery('10001',-8,'bubbles',pending=True)
    assert delete_chat('10001','10001')
    db.ensure_chat_exists('10001','Alpha')
    journal.settle_private_delivery('10001',-8,message_id=81)
    assert 'сообщение' not in journal.get_journal_context()
    journal.record_private_delivery('10001',82,'tool_prelude')
    with db.get_conn() as conn, conn:
        conn.execute("INSERT INTO private_original_state VALUES('10001','82','synthetic',1,1)")
    assert 'сообщение' not in journal.get_journal_context()


def test_message_flood_preserves_state_and_exact_stored_count(database):
    from core import presence
    presence.enter_dialog('10001')
    for i in range(1,151):
        journal.record_private_delivery('10001',i,'bubbles',activity_generation=presence.get_presence()['generation'])
    presence.enter_rest()
    activity=journal.get_journal_context(max_lines=8)
    assert 'личка="alpha"' in activity and 'Отдыхаю.' in activity
    assert 'Отправила 150 сообщений.' in activity
    with db.get_conn() as conn:
        assert conn.execute("SELECT count(*) FROM action_journal WHERE kind='send_message'").fetchone()[0]==150


async def test_real_private_read_ack_only_and_dedup(database):
    from core.tg_adapter import mark_chat_read
    from unittest.mock import AsyncMock
    from pytdbot import types as td
    client=SimpleNamespace(viewMessages=AsyncMock(return_value=td.Ok()),getChat=AsyncMock(return_value=SimpleNamespace(unread_count=0)))
    assert await mark_chat_read(client,10001)  # no messages to read, no actual call
    assert 'прочитанными' not in journal.get_journal_context()
    client.viewMessages.assert_not_awaited()
    assert await mark_chat_read(client,10001,42,exact_read=True)
    assert await mark_chat_read(client,10001,42,exact_read=True)
    client.viewMessages.return_value=td.Error(code=400,message='synthetic failure')
    assert not await mark_chat_read(client,10001,43)
    with db.get_conn() as conn:
        assert [r[0] for r in conn.execute("SELECT message_id FROM action_journal WHERE kind='read'")]==['42']
    assert 'личка="alpha"' in journal.get_journal_context()
    assert 'отметила сообщение прочитанным' in journal.get_journal_context().lower()


async def test_successful_private_search_empty_duplicate_and_peek(database):
    from core.tools.executor import ToolExecutor
    from unittest.mock import AsyncMock
    db.ensure_user_exists('10001','Alpha')
    db.add_memory('10001','synthetic-private-canary')
    db.add_chunk('10001','10001','synthetic-recent-canary')
    backend=SimpleNamespace(embed=AsyncMock(side_effect=RuntimeError('offline synthetic')))
    executor=ToolExecutor(None,backend,'10001','10001')
    async def call(kind,**params):
        return await executor.execute_action({'action_type':kind,'params':params})
    assert not (await call('search_memory',query='missing-other'))['results']
    assert (await call('search_memory',query='synthetic-private-canary'))['results']
    assert not (await call('search_memory',query='synthetic-private-canary'))['results']
    assert (await call('peek_recent_chats',chat_aliases=['alpha']))['status']=='peeked'
    assert (await call('mute_chat',chat_alias='alpha',duration_minutes=5,note='synthetic-mute-canary'))['status']=='muted'
    # Blocked/negative/sandbox actions cannot manufacture global facts.
    assert (await call('mute_chat',chat_alias='none',duration_minutes=5))['status']=='error'
    with db.get_conn() as conn:
        rows=conn.execute("SELECT kind,note,text,meta FROM action_journal WHERE kind IN ('search_memory','peek_recent_chats','mute_chat') ORDER BY id").fetchall()
        assert [(r['kind'],r['note'],r['text'],r['meta']) for r in rows]==[(k,'','','{}') for k in ('search_memory','peek_recent_chats','mute_chat')]
    timeline=journal.get_journal_context()
    assert 'нашла сведения' in timeline.lower() and 'просмотрела недавние чаты' in timeline.lower() and 'заглушила уведомления' in timeline.lower()
    assert 'synthetic-' not in timeline


async def test_private_journal_only_deletion_and_read_race(database):
    from core.memory.originals import mutate
    from core.tg_adapter import mark_chat_read
    from pytdbot import types as td
    from unittest.mock import AsyncMock
    # No archived body is present, yet these exact known activity IDs are revoked.
    journal.record_private_delivery('10001',50,'bubbles')
    journal.record_activity('read','10001',message_id=51)
    mutate('10001',50,None); mutate('10001',51,None)
    assert 'отправила' not in journal.get_journal_context() and 'прочитанными' not in journal.get_journal_context()
    async def raced(**kwargs):
        mutate('10001',52,None) # deletion arrives while read network call is pending
        return td.Ok()
    client=SimpleNamespace(viewMessages=AsyncMock(side_effect=raced))
    assert await mark_chat_read(client,10001,52)
    assert 'прочитанными' not in journal.get_journal_context()
    with db.get_conn() as conn:
        assert {r[0] for r in conn.execute('SELECT telegram_message_id FROM private_original_state WHERE deleted')}=={'50','51','52'}


def _transition_at(conn,state,at,chat=None,topic=None):
    """Drive the production atomic presence trigger with a synthetic clock."""
    with conn:
        conn.execute("""UPDATE presence_state SET state=?,focus_chat_id=?,focus_topic_id=?,
                   updated_at=?,generation=generation+1 WHERE id=1""",
                   (state,chat,topic,at.isoformat()))
    return journal.current_generation(conn)


def test_interval_chronology_groups_actions_without_content(database):
    t=datetime(2026,11,6,15,2,tzinfo=timezone.utc)
    def at(m): return t+timedelta(minutes=m)
    from core.db import get_conn
    with get_conn() as conn:
        _transition_at(conn,'working',at(-1))
        gen=_transition_at(conn,'dialog',at(0),'10001')
        journal.record_activity('read','10001',message_ids=[1,2,3,4],exact_read=True,now=at(2),activity_generation=gen)
        journal.record_private_delivery('10001',11,'bubbles',now=at(3),activity_generation=gen)
        journal.record_private_delivery('10001',12,'bubbles',now=at(5),activity_generation=gen)
        rest=_transition_at(conn,'rest',at(6))
        journal.record_activity('write_diary',now=at(19),activity_generation=rest)
        db.ensure_chat_exists('10002','Beta')
        gen=_transition_at(conn,'dialog',at(44),'10002')
        journal.record_activity('empty_check','10002',now=at(44),activity_generation=gen,empty_reason='telegram')
        _transition_at(conn,'working',at(45))
        gen=_transition_at(conn,'dialog',at(50),'10001')
        journal.record_activity('read','10001',message_ids=[21,22,23],exact_read=True,now=at(51),activity_generation=gen)
        journal.record_activity('write_diary',now=at(51),activity_generation=gen)
        _transition_at(conn,'rest',at(53))
        context=journal.get_journal_context(now=at(54),conn=conn)
    assert '[06.11 15:02–15:08] личка="alpha" | Отметила прочитанными 4 новых сообщения. Отправила 2 сообщения.' in context
    assert '[06.11 15:08–15:46] | Отдыхала. В [15:21] сделала запись в дневнике.' in context
    assert '[06.11 15:46–15:47] личка="beta" | При проверке новых сообщений не было. Не писала.' in context
    assert '[06.11 15:52–15:55] личка="alpha" | Отметила прочитанными 3 новых сообщения. Не отвечала. В [15:53] сделала запись в дневнике.' in context
    assert '[06.11 15:55–сейчас] | Отдыхаю.' in context


def test_pending_and_late_ack_stay_in_original_same_chat_visit(database):
    from pytdbot import types as td
    from core.tg_adapter import private_activity_capture,note_prelude_ack
    from core import presence
    client=object()
    first=presence.enter_dialog('10001')['generation']
    with private_activity_capture(client,10001,'bubbles') as activity:
        activity.capture(td.Message(id=-8,chat_id=10001,is_outgoing=True,sending_state=td.MessageSendingStatePending()))
    presence.enter_rest()
    second=presence.enter_dialog('10001')['generation']
    assert first!=second
    lines=[line for line in journal.get_journal_context().splitlines() if 'личка="alpha" |' in line]
    assert len(lines)==2 and 'Отправка не подтверждена.' in lines[0] and 'Не писала.' not in lines[0]
    note_prelude_ack(client,td.UpdateMessageSendSucceeded(message=td.Message(id=83,chat_id=10001,is_outgoing=True),old_message_id=-8))
    with db.get_conn() as conn:
        assert conn.execute("SELECT activity_generation FROM action_journal WHERE kind='send_message' AND message_id='83'").fetchone()[0]==first
    lines=[line for line in journal.get_journal_context().splitlines() if 'личка="alpha" |' in line]
    assert len(lines)==2 and 'Отправила 1 сообщение.' in lines[0] and 'Отправила' not in lines[1]


def test_note_and_diary_attach_current_unknown_start_rest_without_fake_visit(database):
    from core.tg_adapter import private_activity_capture
    from pytdbot import types as td
    with private_activity_capture(object(),10001,'send_message_brush_off') as activity:
        activity.capture(td.Message(id=84,chat_id=10001,is_outgoing=True))
    journal.record_activity('write_diary')
    current=journal.get_journal_context()
    assert '[?–сейчас] | Отдыхаю.' in current
    assert 'отправила короткое сообщение по уведомлению (личка="alpha")' in current
    assert 'сделала запись в дневнике' in current
    assert 'личка="alpha" |' not in current
    from core import presence
    presence.enter_dialog('10001')
    closed=journal.get_journal_context()
    assert '[?–' in closed and 'Отдыхала.' in closed and 'сделала запись в дневнике' in closed


async def test_empty_check_requires_typed_explicit_zero_and_read_fresh_witness(database):
    from core.tg_adapter import mark_chat_read
    from core import presence
    from pytdbot import types as td
    from unittest.mock import AsyncMock
    gen=presence.enter_dialog('10001')['generation']
    client=SimpleNamespace(viewMessages=AsyncMock(return_value=td.Ok()),getChat=AsyncMock(
        return_value=td.Chat(id=10001,type=td.ChatTypePrivate(user_id=10001),unread_count=None)))
    assert await mark_chat_read(client,10001,still_focused=lambda:True,activity_generation=gen)
    text=journal.get_journal_context()
    assert 'новых сообщений не было' not in text and 'сведения о новых сообщениях не сохранены' in text
    client.getChat.return_value=td.Chat(id=10001,type=td.ChatTypePrivate(user_id=10001),unread_count=0)
    assert await mark_chat_read(client,10001,still_focused=lambda:True,activity_generation=gen)
    assert 'При проверке новых сообщений не было.' in journal.get_journal_context()
    assert await mark_chat_read(client,10001,101,activity_generation=gen)
    assert 'число не сохранено' in journal.get_journal_context()
    assert await mark_chat_read(client,10001,102,activity_generation=gen,exact_read=True)
    assert 'как минимум 1 новое сообщение' in journal.get_journal_context()


def test_bounded_interval_view_never_reports_false_zero(database,monkeypatch):
    from core import presence,activity_sessions
    gen=presence.enter_dialog('10001')['generation']
    journal.record_activity('read','10001',message_ids=[1,2,3,4,5],exact_read=True,activity_generation=gen)
    monkeypatch.setattr(activity_sessions,'_EVENT_LIMIT',3)
    text=journal.get_journal_context()
    assert 'как минимум 3 новых сообщения' in text and 'Показана часть сохранённых действий.' in text
    assert 'не отвечала.' not in text and 'не писала.' not in text
    assert 'Нет доступных подтверждений ответа.' in text
    with db.get_conn() as conn:
        assert conn.execute("SELECT count(*) FROM action_journal WHERE kind='read'").fetchone()[0]==5


async def test_successful_diary_in_pseudocontext_uses_actual_state(database,monkeypatch):
    from core.tools.executor import ToolExecutor
    from core import presence
    from unittest.mock import AsyncMock
    presence.enter_working()
    executor=ToolExecutor(None,None,'system','system')
    # Synthetic successful result from the diary handler; does not expand tool availability.
    monkeypatch.setattr(executor,'_handle_write_diary',AsyncMock(return_value={'type':'write_diary','status':'written'}))
    assert (await executor.execute_action({'action_type':'write_diary','params':{}}))['status']=='written'
    text=journal.get_journal_context()
    assert 'Занимаюсь своими делами.' in text and 'сделала запись в дневнике' in text
