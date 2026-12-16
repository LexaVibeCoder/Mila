"""Only deliberate reads and confirmed sends move originals into the shared archive."""
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from pytdbot import types as td

from core import delivery
from core.groups import archive, context, dialog, focus, inbox, models, outbox


async def test_multiple_reads_one_original_and_caption(invitation, bot, database, monkeypatch):
    note = bot.groups.notices.take()
    assert not database.execute("SELECT 1 FROM chunks").fetchone()
    with database:
        caption = inbox.accept(database, replace(invitation.event, message_id="8", kind="photo", text="caption"))
    visit = focus.enter(bot.groups, note)
    monkeypatch.setattr(models, "complete", AsyncMock(return_value={"content": ""}))
    assert await bot.groups.dialog.step() == 0
    with database:
        database.execute("BEGIN IMMEDIATE")
        for _ in range(2):
            archive.save(database, inbox.message(database, visit.key, "8"), bot.me)
    assert inbox.message(database, visit.key, "8").body == "[photo] caption"
    assert database.execute("SELECT count(*) FROM group_message_meta").fetchone()[0] == 2
    assert database.execute("SELECT count(*) FROM message_archive").fetchone()[0] == 2
    assert {r[0] for r in database.execute("SELECT content FROM chunks")} == {"line-7", "[photo] caption"}
    assert not database.execute("SELECT 1 FROM group_inbox WHERE body IS NOT NULL").fetchone()
    assert not database.execute("SELECT 1 FROM private_chunks").fetchone()
    assert not database.execute("SELECT 1 FROM relationship_pending").fetchone()
    assert not database.execute("SELECT 1 FROM chunks WHERE llm_full_response IS NOT NULL").fetchone()


async def test_rollback_all_read_writes(invitation, bot, database, monkeypatch):
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    data = context.build(database, visit, visit.entry_seq, bot.me)
    with pytest.raises(RuntimeError):
        with database:
            database.execute("BEGIN IMMEDIATE")
            assert dialog.commit_read(database, data, 500, bot.me)
            raise RuntimeError("interruption")
    assert not focus.active().seen_seq
    assert not database.execute("SELECT 1 FROM chunks").fetchone()
    assert not database.execute("SELECT 1 FROM group_seen").fetchone()
    assert inbox.message(database, visit.key, "7").text == "line-7"


@pytest.mark.parametrize("immediate", [True, False])
async def test_own_send_and_repeated_confirmation(invitation, bot, database, monkeypatch, telegram, immediate):
    monkeypatch.setattr(delivery.random, "uniform", lambda *_: 0)
    note = bot.groups.notices.take()
    plan = delivery.plan_brush_off(bot.groups, note, {"chat_alias": note.alias, "text": "alpha"})
    receipt = telegram(8, is_outgoing=True, sender_id=td.MessageSenderUser(user_id=42))
    bot.app.sendMessage = AsyncMock(return_value=receipt if immediate else telegram(
        -5, is_outgoing=True, sending_state=td.MessageSendingStatePending()))
    bot.app.sendChatAction = AsyncMock(return_value=td.Ok())
    assert await delivery.deliver_group(bot.groups, plan) == ("confirmed" if immediate else "pending")
    assert database.execute("SELECT count(*) FROM chunks").fetchone()[0] == int(immediate)
    for _ in range(2):
        outbox.acknowledge(td.UpdateMessageSendSucceeded(message=receipt, old_message_id=-5))
        await bot.handle_new_message(bot.app, receipt)
    assert [r[0] for r in database.execute("SELECT content FROM chunks")] == ["alpha"]
    row = database.execute("SELECT * FROM group_message_meta").fetchone()
    assert row["turn_id"] == plan.turn_id and row["outgoing"] and row["message_id"] == "8"
    assert database.execute("SELECT role FROM message_archive").fetchone()[0] == "assistant"
    assert not database.execute("SELECT 1 FROM group_seen").fetchone()
