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
