"""Private, author-only and topic proof are independent, revocable capabilities."""
import time

import pytest

from core import db
from core.events import ConversationKey, GroupRoute
from core.groups import audience, inbox, members
from core.groups.audience import Audience
from core.groups.policy import GroupOptions, configure_group, policy_for
from core.groups.schema import bind_route


@pytest.fixture
def other(enabled, database):
    key = ConversationKey("-20", "3")
    with database:
        bind_route(database, GroupRoute(key, "forum", "78", "other", "topic", True))
    configure_group(key.chat_id, GroupOptions(mode="active", topics=["3"], providers=["main"]))
    return policy_for(key)


def test_same_claim_independent_proof(originals, database, enabled, other):
    one, two = originals(1), originals(2, key=other.key)
    originals(3, author="102")
    with database:
        database.execute("INSERT INTO memories(mem_id,user_id,content,private_origin) VALUES('f','101','alpha',0)")
        proof = audience.prove(database, "fact", "f", 1, one.key, [one.ref], scope="author")
    assert audience.allowed(database, Audience(enabled), "fact", "f")
    assert audience.allowed(database, Audience(peer="101"), "fact", "f")
    assert not audience.allowed(database, Audience(peer="102"), "fact", "f")
    assert not audience.allowed(database, Audience(other), "fact", "f")
    with database:
        audience.prove(database, "fact", "f", 1, two.key, [two.ref], scope="topic")
        database.execute("UPDATE memory_evidence SET revoked=1 WHERE proof=?", (proof,))
    assert not audience.allowed(database, Audience(enabled), "fact", "f")
    assert not audience.allowed(database, Audience(peer="101"), "fact", "f")
    assert audience.allowed(database, Audience(other), "fact", "f")
    with database:
        inbox.remove(database, "-20", "2")
    assert not audience.allowed(database, Audience(other), "fact", "f")


def test_legacy_and_changed_body(originals, database, enabled):
    e = originals(1)
    item = db.add_memory("101", "old-private")
    assert not audience.allowed(database, Audience(enabled), "fact", item)
    assert audience.allowed(database, Audience(peer="101"), "fact", item)
    with database:
        audience.prove(database, "fact", item, 1, e.key, [e.ref], scope="topic")
    assert audience.allowed(database, Audience(enabled), "fact", item)
    with database:
        database.execute("UPDATE memories SET content='edited' WHERE mem_id=?", (item,))
    assert not audience.allowed(database, Audience(enabled), "fact", item)


@pytest.mark.parametrize("kind", ["summary", "portrait", "plan"])
def test_expiry_join_and_multi_source(originals, database, enabled, kind):
    a, b = originals(1), originals(2)
    now = time.time()
    with database:
        database.execute("""
            INSERT INTO group_items(id,kind,subject,version,body,created,status)
            VALUES('g',?,'101',1,'claim',?,'current')
        """, (kind, now))
        audience.prove(database, kind, "g", 1, a.key, [a.ref, b.ref], scope="topic", valid_until=now+5)
    target = Audience(enabled)
    assert audience.allowed(database, target, kind, "g", now=now)
    assert not audience.allowed(database, target, kind, "g", now=now+10)
    epoch = target.cache_key(database)
    with database:
        members.observe(database, "-10", members.Member("102", "user-2"), source="update")
    assert target.cache_key(database) != epoch
    assert not audience.allowed(database, target, kind, "g")
    with pytest.raises(ValueError):
        audience.prove(database, kind, "g", 1, a.key, [("1", 500)], scope="topic")
