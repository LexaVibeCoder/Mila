"""Public night-process entry points, synthetic originals, real SQLite and recovery."""
import json
from unittest.mock import AsyncMock

import pytest

from core import db
from core.context import buffer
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
