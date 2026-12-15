"""Operator editing, private CRUD, stopping, and erasure have independent audiences."""
import pytest
from fastapi import HTTPException

from core import db
from core.events import ConversationKey, GroupRoute
from core.groups import audience, inbox, recall
from core.groups.policy import GroupOptions, configure_group, policy_for
from core.groups.schema import bind_route
from Mila_observatory.api import memory


@pytest.fixture
def support(database, originals, enabled):
    b = ConversationKey("-20", "4")
    with database:
        bind_route(database, GroupRoute(b, "forum", "88", "other", "other-topic", True))
    configure_group("-20", GroupOptions(mode="active", topics=["4"]))
    a1 = originals(1, "original-a")
    b1 = originals(1, "original-b", key=b)
    mid = db.add_memory("101", "original")
    with database:
        for event in (a1, b1):
            audience.prove(database, "fact", mid, 1, event.key, [event.ref], scope="topic")
            database.execute("INSERT INTO group_vectors VALUES(?,?,'fact',?,1,'model',?)",
                             (*event.key.ids, mid, b'abc'))
        database.execute("INSERT INTO group_items(id,kind,subject,version,body,created,status) "
                         "VALUES('p','portrait','101',1,'derived',1,'current')")
        audience.prove(database, "portrait", "p", 1, a1.key, [a1.ref], scope="topic")
        database.execute("INSERT INTO group_portrait_inputs VALUES('p',?,1)", (mid,))
    return mid, policy_for(b)


async def test_scoped_edit_detaches_proofs_and_rechecks_sources(api, support, database, enabled):
    mid, other = support
    path = f"-10/topics/3/facts/{mid}"
    data = {"text": "new statement", "expected_version": 1}
    target = audience.Audience(enabled)
    search = recall.Recall()
    assert await search.find(target, "facts", "original")
    assert (await api.put(f"-10/topics/4/facts/{mid}", json=data)).status_code == 409
    response = await api.put(path, json=data)
    assert response.status_code == 200 and response.json()["version"] == 2
    new = response.json()["id"]
    assert (await api.put(path, json=data)).status_code == 409
    assert not audience.allowed(database, target, "fact", mid)
    assert not await search.find(target, "facts", "original")
    assert await search.find(target, "facts", "new")
    assert not database.execute("SELECT 1 FROM group_items WHERE id='p'").fetchone()
    assert not database.execute("SELECT 1 FROM group_vectors WHERE chat_id='-10'").fetchone()
    assert database.execute("SELECT 1 FROM group_vectors WHERE chat_id='-20'").fetchone()
    for elsewhere in (audience.Audience(other), audience.Audience(peer="101")):
        assert audience.allowed(database, elsewhere, "fact", mid)
        assert not audience.allowed(database, elsewhere, "fact", new)
    assert (await memory.get_memory(mid)).content == "original"
    with pytest.raises(HTTPException) as exc:
        await memory.get_memory(new)
    assert exc.value.status_code == 404 and not db.delete_memory(new)[0]
    card = (await api.get("-10/memory?topic=3")).json()["card"]["items"]
    assert len(card) == 1 and card[0]["manual"] and card[0]["body"] == "new statement"
    with database:
        inbox.remove(database, "-10", "1")
    assert not db.get_memory(new) and db.get_memory(mid)


def test_private_removal_preserves_independent_confirmations(database, support, enabled):
    mid, other = support
    assert db.delete_memory(mid)[0] and not db.get_memory(mid)
    for policy in (enabled, other):
        rows = audience.visible(database, audience.Audience(policy), "fact", "101")
        assert len(rows) == 1 and rows[0]["body"] == "original"
    assert not audience.visible(database, audience.Audience(peer="101"), "fact", "101")


async def test_clear_is_not_stop_or_forget(sleep_env, api, support, database):
    mid, other = support
    assert (await api.post("-10/stop")).status_code == 200
    assert database.execute("SELECT 1 FROM group_message_meta WHERE chat_id='-10'").fetchone()
    assert (await api.delete("-10/memory")).status_code == 200
    assert not database.execute("SELECT 1 FROM group_message_meta WHERE chat_id='-10'").fetchone()
    assert db.get_user_info("101") and db.get_memory(mid)
    assert audience.allowed(database, audience.Audience(other), "fact", mid)
    assert (await api.delete("101/memory")).status_code == 404
