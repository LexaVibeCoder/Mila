from unittest.mock import AsyncMock
import time
import pytest

from core import action_journal as journal, db, presence
from core.groups import focus, plans, audience
from core.memory import session_memory as wm


@pytest.mark.asyncio
async def test_group_visit_uses_existing_agenda(database,enabled,invitation,bot,originals):
    visit=focus.enter(bot.groups,bot.groups.notices.take())
    assert visit
    event=originals(100,"Я скину ссылку.",author="42",generation=visit.generation,at=int(time.time()))
    with database:
        database.execute("""INSERT INTO group_sends(turn_id,part,total,chat_id,topic_id,policy_version,via,
            parent_id,sending_id,confirmed_id,status,created,updated,generation)
            VALUES('test',0,1,?,?,?,?,?,?,?,'confirmed',?,?,?)""",
            (*enabled.key.ids,enabled.version,"reply_in_group","",100,event.message_id,time.time(),time.time(),visit.generation))
    assert focus.leave(visit.generation,"test")
    result=wm.Extraction(changes=[wm.Change(action="add",text="Пришлю ссылку",due=None,evidence=["m1"])])
    llm=AsyncMock(return_value=result)
    assert await wm.process_once(llm)
    llm.assert_awaited_once()
    rows=plans.current(database,enabled)
    assert len(rows)==1 and rows[0]["own"] and rows[0]["due"] is None
    assert "Пришлю ссылку" in plans.brief(database,enabled,[])[0]
    db.ensure_chat_exists("101","private")
    assert wm.private_context("101")==""
    with database:
        database.execute("UPDATE memory_evidence SET revoked=1 WHERE item_id=?",(rows[0]["item_id"],))
    assert not plans.current(database,enabled)
