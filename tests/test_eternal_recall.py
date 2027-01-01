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

