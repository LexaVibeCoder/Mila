"""Public night-process entry points, synthetic originals, real SQLite and recovery."""
import json
from unittest.mock import AsyncMock

import pytest

from core import db
from core.context import buffer
from core.memory import eternal
from core.sleep import manager, night_batch, processes, state


def models(monkeypatch, fn):
    monkeypatch.setattr(processes, "_create_night_llm", object)
    monkeypatch.setattr(processes, "_create_verifier_llm", object)
    monkeypatch.setattr(processes, "_night_request", fn)


def seed(env):
    ids=[db.add_chunk(env.chat_id,env.user_id,f"source {i}") for i in range(12)]
    rows=env.seed_messages(len(ids),prefix="original",source_chunk_ids=ids)
    return ids,rows


def response(*calls):
    return {"tool_calls":list(calls)}


def ground_cards(env, cards, text):
    """The preceding memory has a verified diary original, not just legacy text."""
    from contextlib import closing
    from core.diary import manager as diary
    entry_id = env.add_diary(text)
    row = next(r for r in diary.get_memory_diary_sources() if r["id"]==entry_id)
    revision = eternal.diary_digest(row)
    with closing(db.get_conn()) as conn, conn:
        for cid in cards:
            record = eternal.get_chunk(cid)
            conn.execute("INSERT INTO eternal_provenance VALUES(?,?,?,?,?)",
                         (cid,eternal.card_digest(record),json.dumps({str(entry_id):revision}),None,None))
        conn.execute("INSERT INTO eternal_reviewed VALUES (?,?)",(entry_id,revision))
    diary.clear_diary()


async def test_reject_then_rejected_or_broken_replacement_keeps_entire_eternal_record(sleep_env, monkeypatch):
    env=sleep_env
    cid=eternal.add_chunk("old","old text",.8)
    original=eternal.get_chunk(cid)
    ground_cards(env,[cid],"old text")
    source=env.add_diary("old text evidence")
    sid=env.begin_sleep()
    calls=[]
    async def request(client,label,**kw):
        calls.append(label)
        assert eternal.get_chunk(cid)==original and eternal.get_chunk_count()==1
        if label.startswith("Проверка"):
            assert "evidence" in str(kw["messages"])
            assert "proposal" in str(kw["messages"])
            if len(calls)==2:
                return response(env.call("reject_changes",reason="unsupported"))
            raise RuntimeError("no second verdict")
        return response(env.call("update_memory_chunk",chunk_id=cid,content_md="new text",source_ids=[source]),
                        env.call("add_memory_chunk",title="extra",content_md="new addition",source_ids=[source]))
    models(monkeypatch,request)
    assert not (await processes.process_diary_analysis(sid))[0]
    assert len(calls)>=4
    assert await manager.recover_from_crash()
    assert eternal.get_chunk(cid)==original and eternal.get_chunk_count()==1
    assert not env.staging(sid) and env.diary_count()==1


@pytest.mark.parametrize("kind",["facts","summary"])
async def test_reject_sees_sources_and_candidate_and_never_mutates(sleep_env,monkeypatch,kind):
    env=sleep_env; ids,rows=seed(env); sid=env.begin_sleep()
    reviews=[]
    async def request(client,label,**kw):
        if label.startswith("Проверка"):
            reviews.append(str(kw["messages"]))
            return response(env.call("reject_changes",reason="unsupported"))
        if kind=="facts":
            return response(env.call("add_user_fact",user_id=env.user_id,content="unapproved",
                                     source_ids=[ids[0]],importance=.3))
        return response(env.call("save_dialog_summary",chat_id=env.chat_id,summary_text="unapproved"))
    models(monkeypatch,request)
    fn=processes.process_user_fact_extraction if kind=="facts" else processes.process_dialog_summarization
    assert not (await fn(sid))[0]
    assert reviews and all(("source 0" if kind=="facts" else "original 0") in r and "unapproved" in r for r in reviews)
    await manager.rollback_all(sid)
    assert env.messages()==rows and not env.summaries() and not env.summary_log(sid)
    assert not env.memory_count("unapproved") and not env.indexer.calls


@pytest.mark.parametrize("scenario",["late","edit","delete","failed_mark","cancel"])
async def test_approved_summary_snapshot_and_recovery(sleep_env,monkeypatch,scenario):
    env=sleep_env; ids,rows=seed(env); sid=env.begin_sleep()
    async def request(client,label,**kw):
        if label.startswith("Проверка"):
            assert env.messages()==rows and not env.summaries()
            return response(env.call("approve_changes",notes="matches"))
        return response(env.call("save_dialog_summary",chat_id=env.chat_id,summary_text="Обсудили погоду."))
    models(monkeypatch,request)
    assert (await processes.process_dialog_summarization(sid))[0]
    assert env.messages()==rows and not env.summaries()
    buffer.push_message(env.chat_id,"late")
    if scenario in ("edit","delete"):
        conn=buffer._get_conn()
        with conn:
            table=buffer._table_name(env.chat_id)
            if scenario=="edit":
                conn.execute(f"UPDATE [{table}] SET content='edited' WHERE id=?",(rows[1]["id"],))
            else:
                conn.execute(f"DELETE FROM [{table}] WHERE id=?",(rows[1]["id"],))
        conn.close()
    if scenario=="failed_mark":
        def fail(_): raise RuntimeError("power loss before commit marker")
        monkeypatch.setattr(manager,"mark_staged_applied", fail)
    before=env.messages()
    if scenario=="cancel":
        assert await manager.recover_from_crash()
    elif scenario=="late":
        assert await manager.commit_all(sid)
        assert [r["content"] for r in env.messages()]==["late"]
        assert len(env.summaries())==len(env.summary_log(sid))==1
        assert env.summary_log(sid)[0]["messages_removed"]==len(rows)
        assert await manager.commit_all(sid)  # stale owner, no second effect
        assert len(env.summaries())==len(env.summary_log(sid))==1
        return
    else:
        assert not await manager.commit_all(sid)
        assert await manager.recover_from_crash()
    assert env.messages()==before and not env.summaries() and not env.summary_log(sid)


@pytest.mark.parametrize("race",["none","edit","delete"])
async def test_private_fact_source_cas_and_index_queue(sleep_env,monkeypatch,race):
    env=sleep_env; ids,_=seed(env); sid=env.begin_sleep()
    async def request(client,label,**kw):
        if label.startswith("Проверка"):
            assert not env.memory_count("approved fact")
            return response(env.call("approve_changes",notes="supported"))
        return response(env.call("add_user_fact",user_id=env.user_id, content="approved fact", source_ids=[ids[0]]))
    models(monkeypatch,request)
    assert (await processes.process_user_fact_extraction(sid))[0]
    assert not env.memory_count("approved fact") and not env.indexer.calls
    if race!="none":
        conn=db.get_conn()
        with conn:
            if race=="edit":
                conn.execute("UPDATE chunks SET content='edited' WHERE chunk_id=?",(ids[0],))
            else:
                conn.execute("DELETE FROM chunks WHERE chunk_id=?",(ids[0],))
        conn.close()
        assert not await manager.commit_all(sid)
        assert await manager.recover_from_crash()
        assert not env.memory_count("approved fact")
    else:
        assert await manager.commit_all(sid)
        assert [r["content"] for r in db.get_pending_memories()]==["approved fact"]
        # Re-evaluating the exact same source snapshot in a different night
        # must not depend on a model reproducing the same wording.
        monkeypatch.setattr(processes,"get_active_dialogs_detail",lambda:[{"chat_id":env.chat_id}])
        async def forbidden(*args,**kw): pytest.fail("already-reviewed evidence was regenerated")
        models(monkeypatch,forbidden)
        sid=env.begin_sleep()
        assert (await processes.process_user_fact_extraction(sid))[0]
        assert await manager.commit_all(sid)
        assert env.memory_count("approved fact")==1


async def test_eternal_replacement_is_atomic_and_restores_every_field(sleep_env,monkeypatch):
    env=sleep_env; cid=eternal.add_chunk("alpha","text",.2); original=eternal.get_chunk(cid)
    second=eternal.add_chunk("beta","keep",.8); previous=eternal.get_chunk(second)
    ground_cards(env,[cid,second],"alpha text beta keep")
    source=env.add_diary("alpha text beta keep updated entry"); sid=env.begin_sleep()
    async def request(client,label,**kw):
        if label.startswith("Проверка"):
            return response(env.call("approve_changes"))
        return response(env.call("update_memory_chunk",chunk_id=cid,content_md="new",title="new title",importance=.7,source_ids=[source]),
                        env.call("delete_memory_chunk",chunk_id=second,reason="updated",source_ids=[source]),
                        env.call("add_memory_chunk",title="replacement",content_md="body",source_ids=[source]))
    models(monkeypatch,request)
    assert (await processes.process_diary_analysis(sid))[0]
    direct=night_batch._apply_eternal
    def crash(conn,payload):
        direct(conn,payload)
        raise RuntimeError("fail before marking applied")
    with monkeypatch.context() as mp:
        mp.setattr(night_batch,"_apply_eternal",crash)
        assert not await manager.commit_all(sid)
    assert await manager.recover_from_crash()
    assert eternal.get_chunk(cid)==original and eternal.get_chunk(second)==previous
    assert eternal.get_chunk_count()==2 and state.get_state()==state.SleepState.AWAKE and env.diary_count()==1
    sid=env.begin_sleep()
    assert (await processes.process_diary_analysis(sid))[0]
    assert await manager.commit_all(sid)
    assert eternal.get_chunk(cid)["version"]==original["version"]+1
    assert not eternal.get_chunk(second)["is_active"] and eternal.get_chunk_count()==2


async def test_late_diary_change_does_not_archive_or_publish(sleep_env,monkeypatch):
    env=sleep_env; source=env.add_diary("prior"); sid=env.begin_sleep()
    async def request(client,label,**kw):
        return response(env.call("approve_changes") if label.startswith("Проверка")
                        else env.call("add_memory_chunk",title="title",content_md="body",source_ids=[source]))
    models(monkeypatch,request)
    assert (await processes.process_diary_analysis(sid))[0]
    env.add_diary("late")
    assert not await manager.commit_all(sid)
    assert await manager.recover_from_crash()
    assert not eternal.get_chunk_count() and env.diary_count()==2


async def test_error_returning_from_successful_commit_cannot_undo_durable_writes(sleep_env, monkeypatch):
    env = sleep_env
    env.add_diary("evidence")
    sid = env.begin_sleep()
    await env.stage_fact(sid)
    original = manager.mark_staged_applied
    def loss_of_ack(ids):
        original(ids)
        raise OSError("lost commit acknowledgement")
    monkeypatch.setattr(manager, "mark_staged_applied", loss_of_ack)
    assert await manager.commit_all(sid)
    assert env.memory_count("alpha fact") == 1 and not env.diary_count()
    await manager.rollback_all(sid)
    assert env.memory_count("alpha fact") == 1 and not env.diary_count()
    assert env.staging(sid) and all(r["applied"] for r in env.staging(sid))


async def test_interrupted_legacy_vector_cleanup_remains_retryable(sleep_env, monkeypatch):
    env = sleep_env
    sid = env.begin_sleep()
    mem = db.add_memory(env.user_id, "legacy", faiss_id=32)
    state.stage_operation(sid, "insert", "memories", mem, {"mem_id": mem})
    def unavailable(ids):
        raise OSError("unavailable index")
    with monkeypatch.context() as mp:
        mp.setattr(env.indexer.vector, "remove_ids", unavailable)
        await manager.rollback_all(sid)
    assert state.get_state() == state.SleepState.SLEEP_ERROR
    assert json.loads(env.staging(sid)[0]["payload"])["undo_faiss_id"] == 32
    assert await manager.recover_from_crash()
    assert env.indexer.vector.removed_ids == [32] and not env.staging(sid)
