"""Cross-component P0 regressions on synthetic original rows only."""
from contextlib import closing

import pytest
from core import db
from core.context import buffer
from core.events import Notification
from core.memory import message_archive, originals
from core.sleep import manager, processes


def seed(env, count=2):
    for i in range(count):
        text = f"original {i}"
        cid = message_archive.record_message(env.chat_id, text, role="user", user_id=env.user_id,
                                             telegram_message_id=i+1)
        buffer.push_message(env.chat_id, text, source_chunk_id=cid)
    return env.messages()


def test_undo_summary_then_edit_never_resurrects_unrelated_new_summary(sleep_env):
    e = sleep_env
    rows = seed(e)
    old_id, count = buffer.compress_messages_into_summary(e.chat_id,"temporary",[r["id"] for r in rows],
                                                         expected_rows=rows,marker="undo-marker")
    assert count == 2
    assert buffer.restore_messages(e.chat_id,rows,marker="undo-marker") == 2
    with closing(buffer._get_conn()) as conn:
        assert not conn.execute("SELECT 1 FROM private_summary_sources WHERE summary_id=?",(old_id,)).fetchone()
    r1, r2 = e.messages()
    buffer.compress_messages_into_summary(e.chat_id,"summary first",[r1["id"]],expected_rows=[r1])
    buffer.compress_messages_into_summary(e.chat_id,"summary second",[r2["id"]],expected_rows=[r2])
    originals.mutate(e.chat_id,1,Notification("text",e.chat_id,e.user_id,"corrected",message_id=1))
    assert [r["content"] for r in e.messages()] == ["corrected"]
    assert [r["content"] for r in e.summaries()] == ["summary second"]


@pytest.mark.parametrize("revoke_before_commit",[True,False])
async def test_verified_summary_and_original_revocation_share_lineage(sleep_env,revoke_before_commit):
    e = sleep_env
    rows = seed(e,12)
    sid = e.begin_sleep()
    executor = processes.StagingExecutor(sid,"dialog_summarization",expected_chat_id=e.chat_id)
    await executor.execute_tool_call(e.call("save_dialog_summary",chat_id=e.chat_id,summary_text="Обсудили погоду."))
    if revoke_before_commit:
        originals.mutate(e.chat_id,1)
        assert await manager.commit_all(sid)
        assert not e.summary_log(sid)
    else:
        assert await manager.commit_all(sid)
        assert len(e.summaries()) == 1
        with closing(db.get_conn()) as conn:
            assert conn.execute("SELECT COUNT(*) FROM private_original_refs WHERE kind='summary_log'").fetchone()[0] == 12
        originals.mutate(e.chat_id,1)
        assert not e.summaries()
        log, = e.summary_log(sid)
        assert log["rolled_back"] and log["summary_text"] is None
    assert [r["content"] for r in e.messages()] == [r["content"] for r in rows[1:]]


@pytest.mark.parametrize("when",["typing","retry"])
async def test_proactive_shared_original_correction_blocks_actual_delivery(sleep_env, monkeypatch, when):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from pytdbot import types
    from core import action_journal, delivery, pipeline, proactive
    from core.presence import enter_dialog

    for cid in ("101","202"):
        db.ensure_chat_exists(cid, "peer " + cid)
    cid = message_archive.record_message("101","shared marker",role="assistant",telegram_message_id=7)
    action_journal.record_send_message("101","shared marker",source_ids=[cid])
    enter_dialog("202",journal=False)
    from core.memory import source_trace
    def prompt(*a,**kw):
        assert "shared marker" not in kw["journal_context"]
        source_trace.remember([(cid,"101",0)])
        return "shared marker"  # Simulate a genuinely recalled original elsewhere in the context.
    monkeypatch.setattr(pipeline,"build_main_llm_system_prompt",prompt)
    async def generate(**kw):
        assert "shared marker" in kw["system_prompt"]
        return {"thoughts":"shared marker","tool_calls":None,"finish_reason":"stop"}
    llm=SimpleNamespace(default_temperature=.7,generate=AsyncMock(side_effect=generate))
    monkeypatch.setattr(pipeline.ThinkPipeline,"main_llm",property(lambda self:llm))
    bot=SimpleNamespace(me=SimpleNamespace(id=42),pipeline=pipeline.ThinkPipeline(None,None,"system","system"),
                        indexer=sleep_env.indexer,messages=SimpleNamespace(_revisions={},is_user_typing=lambda _:False))
    async def typing(*a,**kw):
        if when=="typing": originals.mutate("101",7)
    async def first_send(**kw):
        assert when=="retry"
        originals.mutate("101",7)
        return types.Error(code=500,message="synthetic retry")
    bot.app=SimpleNamespace(sendTextMessage=AsyncMock(side_effect=first_send))
    monkeypatch.setattr(delivery,"send_typing",typing)
    monkeypatch.setattr(delivery.asyncio,"sleep",AsyncMock())
    monkeypatch.setattr(delivery,"mark_chat_read",AsyncMock())
    result=await proactive.run_proactive_turn(bot)
    assert llm.generate.await_count==1 and not result["success"]
    assert bot.app.sendTextMessage.await_count==(1 if when=="retry" else 0)
    assert not db.get_chunk(cid)


@pytest.mark.parametrize("change",["withdrawn","inflight_deleted","inflight_revised","fresh"])
async def test_stale_opt_in_cannot_remove_private_boundary(sleep_env,monkeypatch,change):
    import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from pytdbot import types
    from core import contact_boundary, queue
    from core.memory.indexer import MemoryIndexer

    chat="101"
    db.ensure_chat_exists(chat,"peer")
    contact_boundary.record(chat,1,True)
    text="Можешь снова писать мне"
    msg=SimpleNamespace(sender_id=types.MessageSenderUser(user_id=101),is_outgoing=False,
                        content=types.MessageText(text=types.FormattedText(text=text)),date=int(time.time()))
    notif=Notification("text",chat,chat,text,message_id=2)
    monkeypatch.setattr(queue,"normalize_event",AsyncMock(return_value=notif))
    indexer=MemoryIndexer.__new__(MemoryIndexer)
    indexer._schedule=lambda coro:coro.close()
    coordinator=queue.MessageCoordinate(SimpleNamespace(indexer=indexer))
    monkeypatch.setattr(coordinator,"_worker",AsyncMock())
    if change=="withdrawn":
        message_archive.record_message(chat,text,role="user",telegram_message_id=2)
        originals.mutate(chat,2)
    elif change=="inflight_deleted":
        coordinator._inflight_new[(chat,2)]={"correction":None}
    elif change=="inflight_revised":
        coordinator._inflight_new[(chat,2)]={"correction":Notification("text",chat,chat,"Не пиши мне",message_id=2)}
    await coordinator.handle(None,msg)
    assert contact_boundary.stopped(chat) is (change!="fresh")
    if chat in coordinator._tasks:
        await coordinator._tasks[chat]


async def test_mixed_legacy_summary_omitted_at_night_commit(sleep_env):
    e=sleep_env
    seed(e,1)
    e.seed_messages(11,prefix="legacy")
    before=e.messages()
    sid=e.begin_sleep()
    exe=processes.StagingExecutor(sid,"dialog_summarization",expected_chat_id=e.chat_id)
    await exe.execute_tool_call(e.call("save_dialog_summary",chat_id=e.chat_id,summary_text="Обсудили погоду."))
    assert await manager.commit_all(sid)
    assert e.messages()==before and not e.summaries() and not e.summary_log(sid)
