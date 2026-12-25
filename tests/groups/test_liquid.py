"""Pseudonyms, event-time cutoff, token budget and the actual Decisions protocol."""
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from config import settings
from core import db
from core.events import ConversationKey, GroupEvent, GroupRoute
from core.groups import inbox, liquid
from core.groups.attention import Signal
from core.groups.tokens import count, encoded


@pytest.mark.parametrize("group_type", ["ordinary", "close_circle"])
def test_initiative_still_needs_an_ongoing_conversation(enabled, database, bot, monkeypatch, group_type):
    key = enabled.key
    route = GroupRoute(key, "forum", "77")
    monkeypatch.setattr(liquid.community, "effective", lambda *_: (group_type, True))

    def observe(mid, when, **kwargs):
        with database:
            row = inbox.accept(database, GroupEvent(key, str(mid), "101", when, "line", **kwargs))
            return liquid.build_state(database, Signal(enabled, route, row, "background"), bot.me)

    first = observe(1, 100)
    assert first["relationships"]["group"] == group_type
    assert not first["initiative"]
    assert observe(2, 108)["initiative"]
    assert not observe(3, 900)["initiative"]
    assert not observe(4, 1700, service=True)["initiative"]
    assert not observe(5, 1708)["initiative"]
    assert observe(6, 1712)["initiative"]


def test_decision_payload_no_future_private_data_or_other_topic(database, enabled, bot):
    key = enabled.key
    db.ensure_user_exists("987654", "private-name")
    with database:
        database.execute("UPDATE users SET preferred_name='private-alias', relationship_type='friend'")
    with database:
        rows = [inbox.accept(database, GroupEvent(
            key, str(i), "987654", 10 + i, f"line-{i}", author_name="private-name"))
                for i in range(1, 9)]
        event = inbox.accept(database, GroupEvent(key, "10", "4567", 25, "now", parent_id="1",
                                                  parent_author="987654"))
        future = inbox.accept(database, GroupEvent(key, "9", "987654", 23, "future"))
        other = inbox.accept(database, GroupEvent(ConversationKey("-10", "4"), "12", "101", 22, "other"))
        signal = Signal(enabled, GroupRoute(key, "forum", "77"), event, "background")
        state = liquid.build_state(database, signal, bot.me, anchors=(future, other, rows[0], rows[2]))
    assert [r["text"] for r in state["history"]] == [f"line-{i}" for i in range(4, 9)]
    assert [r["text"] for r in state["anchors"]] == ["line-1", "line-3"]
    assert state["relationships"][state["event"]["reply_to"]] == "friend"
    assert state["relationships"][state["event"]["sender"]] == "unknown"
    for marker in ("future", "other", "private-name", "private-alias", "987654", "4567", "file_id"):
        assert marker not in encoded(state)


def test_oversize_event_preserves_negation_and_end(database, enabled, bot):
    body = "начало " + "а" * 300 + " не приду " + "б" * 300 + " конец"
    with database:
        event = inbox.accept(database, GroupEvent(enabled.key, "1", "101", 20, body))
        signal = Signal(enabled, GroupRoute(enabled.key, "forum", "77"), event, "background")
        state = liquid.build_state(database, signal, bot.me, limit=900)
        assert count(encoded(state)) <= 900
        text = state["event"]["text"]
        assert text.startswith("начало") and text.endswith("конец") and "не приду" in text and "[…]" in text
        with pytest.raises(ValueError):
            liquid.build_state(database, replace(signal, event=replace(event, version=5)), bot.me)


@pytest.mark.parametrize("choice", ["ignore", "look", "reply", "other"])
async def test_real_decisions_request_uses_dedicated_model(enabled, monkeypatch, choice):
    monkeypatch.setattr(settings, "DECISION_API_KEY", "synthetic")
    signal = SimpleNamespace(policy=enabled)
    usage = []

    def respond(request):
        body = json.loads(request.content)
        assert body["model"] == "liquid/d1.3-ultra"
        assert set(body["questions"]) == {"action"}
        assert set(body["questions"]["action"]["criteria"]) == {"ignore", "look", "reply"}
        assert body["questions"]["action"]["instructions"]
        return httpx.Response(200, json={"answers": {"action": {"type": "choice", "choice": choice}},
                                        "usage": {"total_tokens": 15}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        if choice == "other":
            with pytest.raises(ValueError):
                await liquid.decide(client, signal, {}, usage=usage.append)
        else:
            assert await liquid.decide(client, signal, {}, usage=usage.append) == choice
        assert usage == [{"total_tokens": 15}]
