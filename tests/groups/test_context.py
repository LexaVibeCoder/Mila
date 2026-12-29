"""Entry snapshots preserve ordering and source identities within the current topic."""
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from pytdbot import types as td
from tiktoken import registry

from core.events import GroupEvent
from core.groups import bookmarks, context, focus, inbox
from core.llm import persona


def append(database, event, mid, **kwargs):
    with database:
        return inbox.accept(database, replace(event, message_id=str(mid), mentions=(), text=f"line-{mid}", **kwargs))


def test_entry_order_pins_gaps_and_fresh_boundary(invitation, database, bot):
    line = invitation.event
    old = append(database, line, 1)
    append(database, line, 6, outgoing=True, author_kind="self", author_id="42")
    append(database, line, 9, author_id="102", parent_id="7", sent=2000)
    late = append(database, line, 8, parent_id="5")
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    append(database, line, 10)
    data = context.build(database, visit, visit.entry_seq, bot.me)
    assert [int(e.message_id) for e in data.seen] == [1, 6, 7, 8, 9]
    assert [m["role"] for m in data.messages].count("assistant") == 1
    own = next(i for i, msg in enumerate(data.messages) if msg["role"] == "assistant")
    assert data.messages[own]["content"] == "line-6"
    metadata = json.loads(data.messages[own-1]["content"])
    assert metadata["by"] == "Мила" and metadata["ref"] == "m2"
    assert "text" not in metadata and str(data.messages).count("line-6") == 1
    assert "new" not in metadata and not any(e.outgoing for e in data.new)
    assert json.loads(data.messages[own+1]["content"])["mentions_me"]
    assert "line-10" not in str(data.messages)
    assert str(data.messages).count("line-7") == 1
    assert "родитель недоступен" in str(data.messages) and "пропуск" in str(data.messages)
    assert data.labels["m4"] == late and data.labels["m1"] == old
    last = json.loads(data.messages[-1]["content"])
    assert last["to"] == "m3" and last["new"]
    assert last["reply_to"] == context.speaker(line)
    assert last["by"] != context.speaker(line)
    assert data.valid(database)
    with database:
        inbox.remove(database, "-10", "9")
    assert not data.valid(database)


@pytest.mark.parametrize("state", ["rest", "dialog", "working"])
@pytest.mark.parametrize("custom", ["", "private-only-marker"])
def test_shared_persona_does_not_export_private_defaults(invitation, database, bot, runtime, state, custom):
    runtime.set("persona.custom_text", custom)
    private = persona.build_main_llm_system_prompt(
        "user-1", presence={"state": state}, journal_context="", diary_context_override="",
        session_incoming_count=1, include_portraits=False, include_live_needs=False,
    )
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    group = context.build(database, visit, visit.entry_seq, bot.me).messages[0]["content"]
    for name in persona._STATIC_PERSONA:
        fragment = persona.load_prompt(name)
        assert group.count(fragment) == 1
        assert private.count(fragment) == (0 if custom else 1)
    assert (custom or persona.load_prompt("persona/closeness")) in private
    assert "private-only-marker" not in group
    assert group.startswith(persona._get_static_prompt_prefix())
    assert persona.load_prompt("diary/guide") not in group
    assert persona.load_prompt("groups/dialog") not in private


async def test_third_speaker_reply_links_back_through_own_turn(invitation, database, bot, monkeypatch):
    # Reserve the actual tools with the conservative byte budget used on cold start.
    monkeypatch.delitem(registry.ENCODINGS, "cl100k_base", raising=False)
    line = invitation.event
    append(database, line, 8, outgoing=True, author_kind="self", author_id="42",
           parent_id=line.message_id, parent_author=line.author_id)
    append(database, line, 9, author_id="102", parent_id="8", parent_author="42")
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    data = await context.prepare(bot.groups, visit, visit.entry_seq, tools=bot.groups.dialog.tools)
    original, metadata, own, reply = data.messages[-4:]
    first, middle, last = (json.loads(item["content"]) for item in (original, metadata, reply))
    assert own == {"role": "assistant", "content": "line-8"}
    assert middle["text_follows"] and middle["to"] == first["ref"]
    assert last["to"] == middle["ref"] and last["reply_to"] == middle["by"]
    assert len({first["by"], middle["by"], last["by"]}) == 3


async def test_one_fetch_in_topic_only(bot, telegram, invitation, database):
    line = invitation.event
    append(database, line, 8, parent_id="1")
    append(database, line, 9, parent_id="2")
    append(database, line, 10, parent_id="3")
    with database:
        inbox.remove(database, "-10", "3")
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    bot.app.getMessages = AsyncMock(return_value=td.Messages(messages=[
        telegram(1), telegram(2, topic_id=td.MessageTopicForum(forum_topic_id=4)), telegram(3)]))
    for _ in range(2):
        data = await context.prepare(bot.groups, visit, visit.entry_seq)
        assert [e.message_id for e in data.seen] == ["1", "7", "8", "9", "10"]
        assert data.seen[0].seq < 0 and data.valid(database)
        assert inbox.boundary(database, visit.key) == visit.entry_seq
        assert not database.execute("SELECT 1 FROM group_notices").fetchone()
    bot.app.getMessages.assert_awaited_once()
    assert set(bot.app.getMessages.await_args.kwargs["message_ids"]) == {1, 2}


def test_bookmark_and_budget(bot, enabled, database):
    from core.events import GroupRoute
    from core.groups.attention import Signal
    route = GroupRoute(enabled.key, "forum", "77", "alpha", "topic", can_send=True)
    with database:
        old = inbox.accept(database, GroupEvent(enabled.key, "1", "101", 123, "origin"))
        bookmark = inbox.accept(database, GroupEvent(enabled.key, "2", "101", 125, "marker"))
        bookmarks.mark(database, bookmark)
        for mid in range(3, 34):
            inbox.accept(database, GroupEvent(enabled.key, str(mid), "102", mid, "filler"))
        line = inbox.accept(database, GroupEvent(enabled.key, "34", "101", 150, "invitation", parent_id="2", mentions=("42",)))
    bot.groups.notify(Signal(enabled, route, line, "mention"))
    with database:
        database.execute("UPDATE group_notices SET ready=0")
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    data = context.build(database, visit, visit.entry_seq, bot.me)
    assert old in data.seen and len(data.seen) < 34
    small = context.build(database, visit, visit.entry_seq, bot.me, limit=500)
    assert line in small.seen and len(small.seen) < len(data.seen)
    with pytest.raises(context.ContextOverflow):
        context.build(database, visit, visit.entry_seq, bot.me, limit=10)


async def test_selected_media_is_limited_and_closed_by_default(bot, invitation, database, monkeypatch):
    for mid in range(8, 15):
        append(database, invitation.event, mid, kind="photo", file_id=mid)
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    inspect = AsyncMock()
    monkeypatch.setattr(context.media_worker, "download_media_file", inspect)
    data = await context.prepare(bot.groups, visit, visit.entry_seq)
    assert len(data.media) == 3 and "не просмотрено" in str(data.messages)
    inspect.assert_not_called()
