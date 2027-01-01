"""Autobiographical recall is scoped and retains original notes, never guesses provenance."""
from contextlib import closing

from core import db
from core.context import buffer
from core.diary import manager as diary
from core.memory import eternal, source_trace
from core.tools.executor import ToolExecutor, get_tool_definitions


async def search(env, query, *, sandbox=False, seen=None):
    executor = ToolExecutor(None, None, env.user_id, env.chat_id, sandbox=sandbox, seen_memories=seen)
    return await executor._handle_search_memory({"source": "eternal", "query": query})


async def test_recall_archived_note_and_scope(sleep_env):
    env = sleep_env
    note = env.add_diary("Урок игры на гитаре")
    diary.clear_diary()
    assert env.diary_count() == 0
    seen = set()
    result = await search(env, "гитарой", seen=seen)
    assert [r["source_ids"] for r in result["results"]] == [[str(note)]]
    assert result["results"][0]["kind"] == "diary"
    assert result["results"][0]["event_start"] is None
    assert (await search(env, "гитаре", seen=seen))["results"] == []
    assert (await search(env, "гитаре", sandbox=True))["results"] == []
    assert (await search(env, "пароход"))["results"] == []
    from core.tools.executor import group_search_tools
    private = get_tool_definitions("dialog")
    assert any("eternal" in t["function"]["parameters"]["properties"]["source"]["enum"]
               for t in private if t["function"]["name"] == "search_memory")
    assert "eternal" not in str(group_search_tools())


async def test_original_revision_revokes_note(sleep_env):
    env = sleep_env
    cid = db.add_chunk(env.chat_id, env.user_id, "synthetic origin")
    token = source_trace.active.set({cid: [env.chat_id, 0]})
    try:
        env.add_diary("Asterism reflection")
    finally:
        source_trace.active.reset(token)
    assert (await search(env, "asterism"))["results"]
    assert "Asterism" in diary.get_today_diary_context()
    with closing(db.get_conn()) as conn, conn:
        conn.execute("INSERT INTO private_original_state VALUES(?,?,?,?,?)",
                     (env.chat_id, "77", cid, 1, 0))
    assert not (await search(env, "asterism"))["results"]
    assert "Asterism" not in diary.get_today_diary_context()


async def test_legacy_untraceable_preserved_but_not_recalled(sleep_env):
    env = sleep_env
    note = env.add_diary("old diary text")
    cid = eternal.add_chunk("old card", "old card body")
    with closing(buffer._get_conn()) as conn, conn:
        conn.execute("UPDATE diary_entries SET original_sources=NULL WHERE id=?", (note,))
    assert not (await search(env, "old"))["results"]
    assert eternal.get_chunk(cid)["content_md"] == "old card body"
    assert env.diary_count() == 1


def night_models(monkeypatch, fn):
    from core.sleep import processes
    monkeypatch.setattr(processes, "_create_night_llm", object)
    monkeypatch.setattr(processes, "_create_verifier_llm", object)
    monkeypatch.setattr(processes, "_night_request", fn)


async def test_real_night_recall_dates_and_review_cursor(sleep_env, monkeypatch):
    from datetime import datetime
    from core.sleep import manager, processes
    env = sleep_env
    monkeypatch.setattr(buffer, "now_local", lambda:datetime.fromisoformat("2027-02-01T00:15:00+05:00"))
    note = env.add_diary("Вчера я задумалась о том, как важно выслушивать друзей.")
    before = await search(env, "выслушивать")
    assert before["results"][0]["kind"] == "diary"
    calls = []

    async def request(client,label,**kwargs):
        calls.append(label)
        if label.startswith("Проверка"):
            assert "вчера" in str(kwargs["messages"]).lower()
            return {"tool_calls":[env.call("approve_changes")]}
        return {"tool_calls":[env.call("add_memory_chunk",title="Выслушивать друзей",
            content_md="Мне важно выслушивать друзей.",importance=.8,source_ids=[note],
            event_start="2027-01-31")]}
    night_models(monkeypatch,request)
    sid = env.begin_sleep()
    assert (await processes.process_diary_analysis(sid))[0]
    assert not eternal.get_chunk_count()
    assert await manager.commit_all(sid)
    assert len(calls)==2 and not env.diary_count()
    result = await search(env,"выслушивать")
    card, = result["results"]
    assert card["kind"]=="eternal" and card["event_start"]=="2027-01-31"
    assert card["recorded_at"]=="2027-02-01T00:15:00+05:00"
    assert card["source_ids"]==[str(note)]
    sid=env.begin_sleep()
    assert (await processes.process_diary_analysis(sid))[0]
    assert await manager.commit_all(sid)
    assert len(calls)==2  # no regeneration of reviewed archived note
    assert eternal.get_chunk_count()==1


async def test_skip_is_remembered_and_limited_batches_include_archive(sleep_env, monkeypatch):
    from core.sleep import manager, processes
    env=sleep_env
    # More than one bounded night batch, no importance guesses from code.
    ids=[env.add_diary("routine note "+str(n)) for n in range(18)]
    calls=[]
    async def request(client,label,**kwargs):
        assert not label.startswith("Проверка")
        calls.append(kwargs["system_prompt"])
        return {"tool_calls":[env.call("skip_diary")]}
    night_models(monkeypatch,request)
    for remaining in (2,0):
        sid=env.begin_sleep()
        assert (await processes.process_diary_analysis(sid))[0]
        assert await manager.commit_all(sid)
        rows,_=eternal.night_inputs()
        assert len(rows)==remaining
    assert len(calls)==2 and not eternal.get_chunk_count()
    assert len(diary.get_memory_diary_sources())==len(ids)
    sid=env.begin_sleep()
    assert (await processes.process_diary_analysis(sid))[0]
    assert await manager.commit_all(sid)
    assert len(calls)==2


async def test_revoked_after_proposal_keeps_card_and_cursor_unpublished(sleep_env, monkeypatch):
    from core.sleep import manager, processes
    env=sleep_env
    cid=db.add_chunk(env.chat_id,env.user_id,"origin note")
    token=source_trace.active.set({cid:[env.chat_id,0]})
    try:
        note=env.add_diary("revocation example")
    finally:
        source_trace.active.reset(token)
    async def request(client,label,**kwargs):
        return {"tool_calls":[env.call("approve_changes") if label.startswith("Проверка")
                else env.call("add_memory_chunk",title="example",content_md="revocation example",source_ids=[note])]}
    night_models(monkeypatch,request)
    sid=env.begin_sleep()
    assert (await processes.process_diary_analysis(sid))[0]
    with closing(db.get_conn()) as conn, conn:
        conn.execute("INSERT INTO private_original_state VALUES(?,?,?,?,?)",(env.chat_id,"81",cid,1,1))
    assert not await manager.commit_all(sid)
    assert await manager.recover_from_crash()
    assert not eternal.get_chunk_count()
    assert env.diary_count()==1
    assert not (await search(env,"revocation"))["results"]
    assert not env._rows("SELECT * FROM eternal_reviewed")


async def test_unrelated_date_or_source_rejected_before_review(sleep_env, monkeypatch):
    from core.sleep import manager, processes
    env=sleep_env
    note=env.add_diary("eternal note without date")
    seen=[]
    async def request(client,label,**kwargs):
        seen.append(label)
        return {"tool_calls":[env.call("add_memory_chunk",title="eternal",content_md="note",
            source_ids=[note],event_start="2001-01-01")]}
    night_models(monkeypatch,request)
    sid=env.begin_sleep()
    assert not (await processes.process_diary_analysis(sid))[0]
    assert not any(label.startswith("Проверка") for label in seen)
    assert await manager.recover_from_crash()
    assert env.diary_count()==1 and not eternal.get_chunk_count()


async def test_private_entry_point_rejects_group_and_test(sleep_env):
    env=sleep_env
    env.add_diary("private scope marker")
    private_executor=ToolExecutor(None,None,env.user_id,env.chat_id)
    action={"action_type":"search_memory","params":{"query":"marker","source":"eternal"}}
    # The private executor checks the registered chat kind before reading.
    with closing(db.get_conn()) as conn,conn:
        conn.execute("UPDATE chats SET chat_kind='supergroup' WHERE chat_id=?",(env.chat_id,))
    group_result=await private_executor.execute_action(action)
    assert group_result["status"]=="error" and "marker" not in str(group_result)
    test_executor=ToolExecutor(None,None,env.user_id,env.chat_id,sandbox=True)
    test_result=await test_executor.execute_action(action)
    assert not test_result["results"]



import pytest


@pytest.mark.parametrize("change",["edit","merge","withdraw"])
async def test_changed_diary_between_candidate_and_return_never_exposed(sleep_env, monkeypatch, change):
    env=sleep_env
    cid=db.add_chunk(env.chat_id,env.user_id,"origin text")
    token=source_trace.active.set({cid:[env.chat_id,0]})
    try:
        note=env.add_diary("stale candidate")
    finally:
        source_trace.active.reset(token)
    other=env.add_diary("related note")
    validate=eternal._revalidate_recall
    def race(item,sources,expected):
        if change=="edit":
            assert diary.update_diary_entry(note,"changed text")["status"]=="updated"
        elif change=="merge":
            assert diary.apply_diary_reorganization(diary.get_diary_reorganization_batch(),
                [([note,other],"combined note")])
        else:
            with closing(db.get_conn()) as conn,conn:
                conn.execute("INSERT INTO private_original_state VALUES(?,?,?,?,?)",(env.chat_id,"81",cid,1,1))
        return validate(item,sources,expected)
    monkeypatch.setattr(eternal,"_revalidate_recall",race)
    result=await search(env,"candidate")
    assert result["results"]==[]


async def test_deactivated_card_between_candidate_and_return_never_exposed(sleep_env,monkeypatch):
    import json
    from core.sleep import manager,processes
    env=sleep_env
    note=env.add_diary("old record")
    async def request(client,label,**kwargs):
        return {"tool_calls":[env.call("approve_changes") if label.startswith("Проверка")
                else env.call("add_memory_chunk",title="old record",content_md="old record",source_ids=[note])]}
    night_models(monkeypatch,request)
    sid=env.begin_sleep()
    assert (await processes.process_diary_analysis(sid))[0]
    assert await manager.commit_all(sid)
    validate=eternal._revalidate_recall
    def race(item,sources,expected):
        assert item["kind"]=="eternal"
        eternal.deactivate_chunk(item["id"])
        return validate(item,sources,expected)
    monkeypatch.setattr(eternal,"_revalidate_recall",race)
    assert (await search(env,"old record"))["results"]==[]


async def test_tool_without_trace_retains_unattested_entry(sleep_env):
    env=sleep_env
    executor=ToolExecutor(None,None,env.user_id,env.chat_id)
    action={"action_type":"write_diary","params":{"entry":"unknown provenance"}}
    assert (await executor.execute_action(action))["status"]=="written"
    assert env.diary_count()==1
    assert (await search(env,"unknown provenance"))["results"]==[]
