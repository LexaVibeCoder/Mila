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


@pytest.mark.asyncio
async def test_group_summary_grants_and_refresh(database,enabled,invitation,bot,originals):
    from core.groups.context import build
    from core.llm.turn_memory import refresh_group_activity
    visit=focus.enter(bot.groups,bot.groups.notices.take())
    event=originals(100,"Закрытая синтетическая тема.",author="42",generation=visit.generation,at=int(time.time()))
    with database:
        database.execute("""INSERT INTO group_sends(turn_id,part,total,chat_id,topic_id,policy_version,via,
            parent_id,sending_id,confirmed_id,status,created,updated,generation)
            VALUES('test',0,1,?,?,?,?,?,?,?,'confirmed',?,?,?)""",
            (*enabled.key.ids,enabled.version,"reply_in_group","",100,event.message_id,time.time(),time.time(),visit.generation))
    assert focus.leave(visit.generation,"test")
    assert await wm.process_once(AsyncMock(return_value=wm.Extraction(changes=[])))
    grants=[]
    scoped=journal.get_journal_context(target_chat=enabled.key.chat_id,target_topic=enabled.key.topic_id,
                                       include_dialogue=True,grants=grants)
    assert "Закрытая синтетическая тема." in scoped and len(grants)==1
    assert grants[0][0]=="session_summary"
    assert "Закрытая синтетическая тема." not in journal.get_journal_context()
    assert "Закрытая синтетическая тема." not in journal.get_journal_context(target_chat=enabled.key.chat_id,target_topic="4",
                                       include_dialogue=True,grants=[])
    base="test system"
    messages=[{"role":"system","content":journal.append_activity(base,scoped)}]
    assert "Закрытая синтетическая тема." in refresh_group_activity(messages,base,policy=enabled,grants=grants)[0]["content"]
    assert "Закрытая синтетическая тема." not in refresh_group_activity(messages,base,policy=enabled,grants=[])[0]["content"]
    with database:
        database.execute("UPDATE memory_evidence SET revoked=1 WHERE item_id=?",(grants[0][1],))
    assert "Закрытая синтетическая тема." not in refresh_group_activity(messages,base,policy=enabled,grants=grants)[0]["content"]


@pytest.mark.asyncio
async def test_group_prior_revoked_while_waiting_for_provider(database,enabled,invitation,bot,originals,monkeypatch):
    from core.groups import budget,models
    visit=focus.enter(bot.groups,bot.groups.notices.take())
    event=originals(100,"Я скину ссылку.",author="42",generation=visit.generation,at=int(time.time()))
    with database:
        database.execute("""INSERT INTO group_sends(turn_id,part,total,chat_id,topic_id,policy_version,via,
            parent_id,sending_id,confirmed_id,status,created,updated,generation)
            VALUES('test',0,1,?,?,?,?,?,?,?,'confirmed',?,?,?)""",
            (*enabled.key.ids,enabled.version,"reply_in_group","",100,event.message_id,time.time(),time.time(),visit.generation))
    assert focus.leave(visit.generation,"test")
    result=wm.Extraction(changes=[wm.Change(action="add",text="Пришлю ссылку",due=None,evidence=["m1"])])
    assert await wm.process_once(AsyncMock(return_value=result))
    job=database.execute("SELECT * FROM session_memory_jobs").fetchone()
    snapshot=wm._snapshot(database,job)
    prior=wm._prior(database,snapshot)
    assert prior
    provider=AsyncMock()
    monkeypatch.setattr(models,"complete",provider)
    async def queued(policy,model,request,**kwargs):
        with database:
            database.execute("UPDATE memory_evidence SET revoked=1 WHERE item_kind='plan'")
        return await request(lambda _: None)
    monkeypatch.setattr(budget,"call",queued)
    with pytest.raises(budget.CallDenied):
        await wm.extract(snapshot,prior)
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_night_agenda_does_not_discard_two_distinct_promises_in_one_message(database,enabled,invitation,bot,originals):
    from core.groups import summaries,episodes
    visit=focus.enter(bot.groups,bot.groups.notices.take())
    event=originals(100,"Я пришлю ссылку и принесу книгу.",author="42",generation=visit.generation,at=int(time.time()))
    with database:
        database.execute("""INSERT INTO group_sends(turn_id,part,total,chat_id,topic_id,policy_version,via,
            parent_id,sending_id,confirmed_id,status,created,updated,generation)
            VALUES('test',0,1,?,?,?,?,?,?,?,'confirmed',?,?,?)""",
            (*enabled.key.ids,enabled.version,"reply_in_group","",100,event.message_id,time.time(),time.time(),visit.generation))
    assert focus.leave(visit.generation,"test")
    result=wm.Extraction(changes=[wm.Change(action="add",text="Пришлю ссылку",due=None,evidence=["m1"])])
    assert await wm.process_once(AsyncMock(return_value=result))
    episode=episodes.plan(database,enabled.key,night=True)[0]
    packet=episode.packet()
    own_label=next(key for key,row in episode.sources.items() if row.mid==event.message_id)
    by=next(key for key,author in episode.people.items() if author=="42")
    findings=summaries.Summary(items=[
        summaries.Finding(kind="promise",text="Пришлю ссылку",by=by,evidence=[own_label]),
        summaries.Finding(kind="promise",text="Принесу книгу",by=by,evidence=[own_label])])
    with database:
        assert summaries.publish(database,enabled,episode,findings)
        assert plans.publish(database,enabled,episode,findings)
    bodies={r["body"] for r in plans.current(database,enabled)}
    assert bodies=={"Пришлю ссылку","Принесу книгу"}
