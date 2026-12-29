"""Focus consumes exactly one displayed version per arrival and never consults Liquid."""
import asyncio
import time
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from core.events import GroupEvent
from core.groups import dialog, focus, inbox, models
from core.groups.policy import GroupOptions, configure_group
from pytdbot import types as td


@pytest.fixture
def visit(bot, invitation, monkeypatch):
    monkeypatch.setattr(models, "complete", AsyncMock(return_value={"content": ""}))
    bot.groups.decide = AsyncMock(return_value="ignore")
    bot.groups.dialog.clock = lambda: time.time() + 10
    return focus.enter(bot.groups, bot.groups.notices.take())


async def test_batch_during_entry_and_retry(visit, bot, telegram, database, monkeypatch):
    calls = []

    async def generate(data, *, review, prelude=None):
        assert not review
        calls.append([event.message_id for event in data.new])
        if len(calls) == 1:
            await bot.groups.resolve(bot.app, telegram(8))
        return "silence", {}

    active = bot.groups.dialog
    monkeypatch.setattr(active, "generate", generate)
    assert await active.step() == 0
    assert focus.active().seen_seq == visit.entry_seq
    assert await active.step() == 0
    assert await active.step() is None
    assert calls == [["7"], ["8"]]
    assert [r[0] for r in database.execute("SELECT message_id FROM group_seen ORDER BY seq")] == ["7", "8"]
    assert not database.execute("SELECT 1 FROM group_holds").fetchone()
    bot.groups.decide.assert_not_called()
    assert database.execute("SELECT 1 FROM group_log WHERE reason='focused'").fetchone()


async def test_provider_failure_keeps_cursor_and_message(visit, bot, monkeypatch, database):
    active = bot.groups.dialog
    request = AsyncMock(side_effect=[TimeoutError(), {"content": ""}])
    monkeypatch.setattr(models, "complete", request)
    assert await active.step() == 5
    assert not focus.active().seen_seq
    assert not database.execute("SELECT 1 FROM group_seen").fetchone()
    assert await active.step() > 0 and request.await_count == 1
    active.retry_at = 0
    assert await active.step() == 0
    assert focus.active().seen_seq == visit.entry_seq
    assert request.await_count == 2


async def test_exit_during_generation_does_not_consume(visit, bot, database, monkeypatch):
    async def leave(*args, **kwargs):
        focus.leave(visit.generation, "switched")
        return {"content": "line"}
    monkeypatch.setattr(models, "complete", leave)
    await bot.groups.dialog.step()
    assert not database.execute("SELECT 1 FROM group_seen").fetchone()
    assert not database.execute("SELECT 1 FROM group_sends").fetchone()


async def test_other_topic_remains_background(bot, enabled, database, telegram, monkeypatch):
    configure_group("-10", GroupOptions(mode="active", topics=["3", "4"], providers=["main"]))
    bot.groups.decide = AsyncMock(return_value="reply")
    await bot.groups.resolve(bot.app, telegram(1))
    await asyncio.gather(*bot.groups.decisions.running.values())
    with database:
        database.execute("UPDATE group_notices SET ready=0")
    assert focus.enter(bot.groups, bot.groups.notices.take())
    bot.app.getForumTopic.return_value = td.ForumTopic(info=td.ForumTopicInfo(chat_id=-10, forum_topic_id=4))
    await bot.groups.resolve(bot.app, telegram(2, topic_id=td.MessageTopicForum(forum_topic_id=4)))
    await asyncio.gather(*bot.groups.decisions.running.values())
    assert bot.groups.decide.await_count == 2
    assert bot.groups.decide.await_args.args[0].event.key.topic_id == "4"


async def test_schedule_and_overload(visit, bot, database):
    assert await bot.groups.dialog.step() == 0
    visit = focus.active()
    first = GroupEvent(visit.key, "8", "101", 123, "line", received=100, seq=8)
    assert dialog.schedule(visit, [first], bot.me, 100) == (1.5, 8)
    assert dialog.schedule(visit, [replace(first, mentions=("42",))], bot.me, 100) == (.25, 8)
    assert dialog.schedule(visit, [first, replace(first, received=105.7)], bot.me, 106)[0] == 0
    assert dialog.schedule(visit, [first]*12, bot.me, 100)[0] == 0
    with database:
        for i in range(8, 8+dialog.BACKLOG+1):
            inbox.accept(database, replace(first, message_id=str(i)))
    await bot.groups.dialog.step()
    assert not focus.active()
    assert database.execute("SELECT exit_reason FROM group_visits").fetchone()[0] == "overload"
    assert database.execute("SELECT count(*) FROM group_seen").fetchone()[0] == 1


async def test_hidden_sender_does_not_restart_the_last_exchange(visit, bot, database):
    from core import db

    active = bot.groups.dialog
    assert await active.step() == 0
    models.complete.reset_mock()
    db.ensure_user_exists("303", "test-hidden")
    with database:
        database.execute("UPDATE users SET relationship_type='blocked' WHERE user_id='303'")
        hidden = inbox.accept(database, GroupEvent(visit.key, "8", "303", 123, "hidden"))
    assert hidden
    await active.step()
    models.complete.assert_not_called()
    assert focus.active().seen_seq == visit.entry_seq
    with database:
        visible = inbox.accept(database, GroupEvent(visit.key, "9", "101", 124, "visible"))
    await active.step()
    models.complete.assert_awaited_once()
    assert "hidden" not in str(models.complete.await_args.args[0])
    assert focus.active().seen_seq == visible.seq
    assert not database.execute("SELECT 1 FROM group_seen WHERE message_id='8'").fetchone()


async def test_deleted_last_input_during_route_check_has_no_turn(visit, bot, database, monkeypatch):
    active = bot.groups.dialog
    assert await active.step() == 0
    models.complete.reset_mock()
    with database:
        inbox.accept(database, GroupEvent(visit.key, "8", "101", 123, "later"))
    resolve = dialog.roster.resolve_route

    async def remove_during_lookup(*args):
        with database:
            inbox.remove(database, visit.key.chat_id, "8")
        return await resolve(*args)

    monkeypatch.setattr(dialog.roster, "resolve_route", remove_during_lookup)
    await active.step()
    models.complete.assert_not_called()
    assert focus.active().seen_seq == visit.entry_seq
