"""The operator view goes through the same audience checks as a conversation."""
import json

from core import db
from core.events import ConversationKey, GroupRoute
from core.groups import audience, context, episodes, focus, inbox, plans, summaries
from core.groups.policy import GroupOptions, configure_group, policy_for
from core.groups.schema import bind_route


def fact(conn, event, mid, content, scope="topic"):
    conn.execute("INSERT INTO memories(mem_id,user_id,content,private_origin) VALUES(?,?,?,0)",
                 (mid, event.author_id, content))
    audience.prove(conn, "fact", mid, 1, event.key, [event.ref], scope=scope)


async def test_preview_matches_turn_without_private_or_sensitive_content(
        api, enabled, database, bot, invitation, originals):
    event = originals(8, "evidence-a", author_name="person-a")
    db.add_memory("101", "private-canary")
    with database:
        fact(database, event, "a", "fact-a")
        fact(database, event, "b", "sensitive-canary", scope="sensitive")
        database.execute("UPDATE users SET preferred_name='nickname-canary' WHERE user_id='101'")
    visit = focus.enter(bot.groups, bot.groups.notices.take())
    turn = context.build(database, visit, event.seq, bot.me)
    response = await api.get("-10/memory?topic=3")
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert "canary" not in response.text
    data = response.json()
    assert data["classification"] == "unknown" and data["assessment"] is None
    assert data["roster"]["known"] == 1 and not data["roster"]["complete"]
    turn_header=json.loads(turn.messages[1]["content"])
    assert "self_activity" not in turn_header  # internal system facts are not a participant packet
    assert data["preview"] == turn_header
    assert data["preview"]["people"][context.speaker(event)]["details"] == ["fact-a"]
    assert data["card"]["items"][0]["sources"][0]["text"] == "evidence-a"
    assert not database.execute("SELECT 1 FROM group_seen").fetchone()
    assert not database.execute("SELECT 1 FROM group_calls").fetchone()
    assert not bot.app.getChat.called


async def test_visible_episodes_agenda_and_source_revocation(api, enabled, originals, database):
    event = originals(2, "line-a", author_name="user-1")
    episode, = episodes.plan(database, event.key, night=True)
    summary = summaries.Summary(items=[
        summaries.Finding(kind="decision", by="p1", text="choice-a", evidence=["m1"])])
    with database:
        assert summaries.publish(database, enabled, episode, summary)
        assert plans.publish(database, enabled, episode, summary)
    data = (await api.get("-10/memory?topic=3")).json()
    assert data["episodes"][0]["items"][0]["text"] == "choice-a"
    assert data["agreements"][0]["sources"][0]["message"] == "2"
    assert "choice-a" in str(data["preview"]["summaries"])
    with database:
        inbox.remove(database, "-10", "2")
    assert "choice-a" not in (await api.get("-10/memory?topic=3")).text


async def test_one_topic_never_discloses_another_original(api, enabled, originals, database, runtime):
    other = ConversationKey("-10", "5")
    configure_group("-10", GroupOptions(mode="active", providers=["main"], topics=["3", "5"]))
    with database:
        bind_route(database, GroupRoute(other, "forum", "77", "alpha", "other", True))
    originals(1, "line-a")
    second = originals(2, "other-canary", key=other)
    with database:
        fact(database, second, "second", "fact-canary")
        fact(database, second, "shared", "shared-fact", "public")
    data = (await api.get("-10/memory?topic=3")).json()
    assert "canary" not in str(data)
    item, = data["card"]["items"]
    assert item["body"] == "shared-fact" and item["sources"] == []
    assert "fact-canary" in (await api.get("-10/memory?topic=5")).text
    assert (await api.get("-10/memory?topic=3&peer=999")).json()["card"] is None
    runtime.set_group_defaults({"mode": "shadow", "external": True})
    assert not policy_for(enabled.key).active
    data = (await api.get("-10/memory?topic=3")).json()
    assert not data["preview"] and not data["card"]
    assert (await api.get("-20/memory?topic=3")).status_code == 404
