"""Working memory integration uses canonical, confirmed receipts only."""
from contextlib import closing
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from core import action_journal as journal, db, presence
from core.memory import session_memory as wm, originals
from core.memory.message_archive import record_message


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(db,"DB_PATH",str(tmp_path/"mila.db"))
    db.init_db()
    db.ensure_chat_exists("101","Alpha")
    db.ensure_chat_exists("102","Beta")
    return "101"


def deliver(chat, text, mid, *, via="dialog", confirmed=True):
    gen=presence.get_presence()["generation"]
    chunk=record_message(chat,text,role="assistant",user_id="99",telegram_message_id=mid)
    if confirmed:
        journal.record_private_delivery(chat,mid,via,activity_generation=gen)
    return chunk


def visit(chat,text="Я пришлю тебе ссылку завтра.",mid=100):
    presence.enter_dialog(chat)
    cid=deliver(chat,text,mid)
    presence.enter_rest()
    return cid


def candidate(action="add",item=None,text="Пришлю ссылку",due=None,evidence=None):
    return wm.Extraction(changes=[wm.Change(action=action,item=item,text=text,due=due,evidence=evidence or ["m1"])])


@pytest.mark.asyncio
async def test_completed_visit_and_shared_private_context(store):
    presence.enter_dialog(store)
    deliver(store,"Я пришлю тебе ссылку завтра.",101)
    llm=AsyncMock(return_value=candidate())
    assert not await wm.process_once(llm) # still in dialog
    presence.enter_rest()
    assert await wm.process_once(llm)
    llm.assert_awaited_once()
    assert "Пришлю ссылку" in wm.private_context("102")
    assert wm.private_context("missing")==""
    assert not await wm.process_once(llm)
    llm.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_and_completion_are_one_item(store):
    visit(store)
    assert await wm.process_once(AsyncMock(return_value=candidate()))
    visit(store,"Вышлю ссылку позже.",101)
    assert await wm.process_once(AsyncMock(return_value=candidate("update","p1","Пришлю ссылку позже",None)))
    assert "Пришлю ссылку позже" in wm.private_context(store)
    visit(store,"Я уже отправила ссылку.",102)
    assert await wm.process_once(AsyncMock(return_value=candidate("complete","p1","",None)))
    assert wm.private_context(store)==""
    with closing(db.get_conn()) as conn:
        assert conn.execute("SELECT count(*) FROM private_working_items").fetchone()[0]==1


@pytest.mark.asyncio
async def test_no_draft_or_one_shot_creates_obligation(store):
    presence.enter_dialog(store)
    deliver(store,"draft",100,confirmed=False)
    deliver(store,"one-shot",101,via="send_message_brush_off")
    presence.enter_rest()
    llm=AsyncMock(return_value=candidate())
    assert await wm.process_once(llm)
    llm.assert_not_awaited()
    assert wm.private_context(store)==""


@pytest.mark.asyncio
async def test_bad_extraction_preserves_previous_and_retries(store):
    visit(store)
    assert await wm.process_once(AsyncMock(return_value=candidate()))
    visit(store,"Новый план",101)
    assert not await wm.process_once(AsyncMock(side_effect=RuntimeError("network")))
    assert "Пришлю ссылку" in wm.private_context(store)
    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE session_memory_jobs SET retry_at=0 WHERE digest IS NULL")
    assert await wm.process_once(AsyncMock(return_value=wm.Extraction(changes=[])))
    assert "Пришлю ссылку" in wm.private_context(store)


@pytest.mark.asyncio
async def test_source_deleted_before_commit(store):
    cid=visit(store)
    async def malicious_result(snapshot,prior):
        with closing(db.get_conn()) as conn, conn:
            conn.execute("DELETE FROM chunks WHERE chunk_id=?",(cid,))
        return candidate()
    assert not await wm.process_once(malicious_result)
    assert wm.private_context(store)==""


@pytest.mark.asyncio
async def test_revoked_original_not_in_working_context(store):
    cid=visit(store)
    assert await wm.process_once(AsyncMock(return_value=candidate()))
    with closing(db.get_conn()) as conn, conn:
        conn.execute("DELETE FROM chunks WHERE chunk_id=?",(cid,))
        originals._invalidate_refs(conn,cid)
    assert wm.private_context(store)==""


def timeline(chat=None,*,owner=False,topic=None):
    return journal.get_journal_context(target_chat=chat,target_topic=topic,include_dialogue=True,owner=owner)


@pytest.mark.asyncio
async def test_short_single_quote_scope_and_revocation(store):
    cid=visit(store,"Привет, синтетическая реплика.")
    llm=AsyncMock(return_value=wm.Extraction(changes=[]))
    assert await wm.process_once(llm)
    llm.assert_awaited_once()
    assert "Привет, синтетическая реплика." in timeline("102")
    assert timeline("102").count("В этой сессии ответа не было.")==1
    assert "синтетическая реплика" in timeline(owner=True)
    assert "синтетическая реплика" not in timeline()
    assert "синтетическая реплика" not in timeline("-10",topic="3")
    with closing(db.get_conn()) as conn, conn:
        conn.execute("DELETE FROM chunks WHERE chunk_id=?",(cid,))
        originals._invalidate_refs(conn,cid)
    assert "синтетическая реплика" not in timeline("102")


@pytest.mark.asyncio
async def test_long_single_message_not_duplicating_no_response(store):
    visit(store,"Длинная синтетическая реплика. "*20)
    llm=AsyncMock(return_value=wm.Extraction(changes=[],summary="Рассказала о синтетическом примере, но не получила ответа.",
        summary_evidence=["m1"]))
    assert await wm.process_once(llm)
    text=timeline("102")
    assert "Рассказала о синтетическом примере, но не получила ответа." in text
    assert "В этой сессии ответа не было." not in text
    assert "Длинная синтетическая реплика" not in text
    llm.assert_awaited_once()


@pytest.mark.asyncio
async def test_late_receipt_invalidates_one_message_summary(store):
    presence.enter_dialog(store)
    gen=presence.get_presence()["generation"]
    deliver(store,"Первый пример.",100)
    presence.enter_rest()
    llm=AsyncMock(return_value=wm.Extraction(changes=[],summary="Отправила два примера",summary_evidence=["m1","m2"]))
    assert await wm.process_once(llm)
    assert "В этой сессии ответа не было." in timeline("102")
    record_message(store,"Второй пример.",role="assistant",user_id="99",telegram_message_id=101)
    journal.record_private_delivery(store,101,"dialog",activity_generation=gen)
    assert "Первый пример." not in timeline("102")
    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE session_memory_jobs SET retry_at=0 WHERE generation=?",(gen,))
    assert await wm.process_once(llm)
    assert "Отправила два примера" in timeline("102")
    assert "В этой сессии ответа не было." not in timeline("102")


@pytest.mark.asyncio
async def test_unmatched_incoming_never_claims_no_response(store):
    presence.enter_dialog(store)
    deliver(store,"Первый пример.",100)
    record_message(store,"Уже ответили",role="user",user_id=store,telegram_message_id=101)
    presence.enter_rest()
    assert await wm.process_once(AsyncMock(return_value=wm.Extraction(changes=[])))
    assert "В этой сессии ответа не было." not in timeline("102")


def ready_all():
    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE session_memory_jobs SET retry_at=0")


@pytest.mark.asyncio
async def test_failed_older_visit_waits_before_newer_and_terminal_retry_bound(store):
    older=visit(store,"Обещаю написать.",100)
    failing=AsyncMock(side_effect=RuntimeError("invalid"))
    assert not await wm.process_once(failing)
    visit(store,"Уже написала.",101)
    ready_all()
    assert not await wm.process_once(failing)  # second attempt of old visit
    # Failed old visit has not reached retry deadline. New same-chat visit
    # must not jump it even though newer job is eligible in the SQL query.
    calls=failing.await_count
    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE session_memory_jobs SET retry_at=0 WHERE generation=(SELECT max(generation) FROM session_memory_jobs)")
    assert not await wm.process_once(failing)
    assert failing.await_count==calls
    ready_all()
    assert not await wm.process_once(failing)  # terminal third attempt
    assert failing.await_count==wm.MAX_FAILURES
    ready_all()
    newer=AsyncMock(return_value=wm.Extraction(changes=[]))
    assert await wm.process_once(newer) # later visit can finish now
    ready_all()
    assert not await wm.process_once(failing)
    assert failing.await_count==wm.MAX_FAILURES
    # A new receipt in the older visit changes the digest, so re-extraction is
    # eligible, but the result can only refine the old historical summary.
    with closing(db.get_conn()) as conn:
        gen=conn.execute("SELECT min(generation) FROM session_memory_jobs").fetchone()[0]
    record_message(store,"Поздняя реплика.",role="assistant",user_id="99",telegram_message_id=103)
    journal.record_private_delivery(store,103,"dialog",activity_generation=gen)
    late=AsyncMock(return_value=candidate(evidence=["m1"]))
    ready_all()
    assert await wm.process_once(late)
    assert late.await_count==1 and wm.private_context(store)==""


@pytest.mark.asyncio
async def test_late_old_ack_after_completed_promise_does_not_resurrect(store):
    visit(store,"Обещаю написать.",100)
    assert await wm.process_once(AsyncMock(return_value=candidate()))
    visit(store,"Я уже написала.",101)
    assert await wm.process_once(AsyncMock(return_value=candidate("complete","p1","",None)))
    assert wm.private_context(store)==""
    with closing(db.get_conn()) as conn:
        gen=conn.execute("SELECT min(generation) FROM session_memory_jobs").fetchone()[0]
    record_message(store,"Старая задержанная реплика.",role="assistant",user_id="99",telegram_message_id=102)
    journal.record_private_delivery(store,102,"dialog",activity_generation=gen)
    ready_all()
    assert await wm.process_once(AsyncMock(return_value=candidate(evidence=["m2"])))
    assert wm.private_context(store)==""
    with closing(db.get_conn()) as conn:
        assert conn.execute("SELECT count(*) FROM private_working_items").fetchone()[0]==1


@pytest.mark.asyncio
async def test_late_receipt_same_visit_only_new_evidence_changes_active_list(store):
    visit(store,"Обещала первую вещь.",100)
    assert await wm.process_once(AsyncMock(return_value=candidate()))
    with closing(db.get_conn()) as conn:
        gen=conn.execute("SELECT generation FROM session_memory_jobs").fetchone()[0]
    record_message(store,"Ещё реплика.",role="assistant",user_id="99",telegram_message_id=102)
    journal.record_private_delivery(store,102,"dialog",activity_generation=gen)
    ready_all()
    # Different wording about an old source alone must not create another item.
    assert await wm.process_once(AsyncMock(return_value=candidate(text="Перефразированное старое обещание",evidence=["m1"])))
    assert "Перефразированное" not in wm.private_context(store)


def test_combined_packet_total_budget(monkeypatch):
    s=wm.Source("chunk","1",1,True,"99","слово "*500,"2027-01-01T10:00:00+00:00")
    snap=wm.Snapshot(1,"101",None,"2027-01-01T10:01:00+00:00",tuple([s]*40),False,False,"digest",())
    prior={f"p{i}":{"body":"деталь "*100,"due":None} for i in range(12)}
    packet=wm._packet(snap,prior)
    from core.llm.persona import load_prompt
    assert wm.count(wm.encoded(packet))+wm.count(load_prompt("memory/session_memory"))+128<=wm.MAX_INPUT
    assert packet["partial"]


@pytest.mark.asyncio
async def test_explicit_refusal_not_converted_to_own_obligation(store):
    visit(store,"Нет, не обещаю присылать ссылку.")
    assert await wm.process_once(AsyncMock(return_value=candidate()))
    assert wm.private_context(store)==""
