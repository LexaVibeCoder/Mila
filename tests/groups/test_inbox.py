"""Synthetic ordering, version and retention checks."""
from dataclasses import replace
from time import time

import pytest

from core import db
from core.events import ConversationKey, GroupEvent
from core.groups import inbox


def item(key, mid, **kwargs):
    return GroupEvent(key, str(mid), "101", 123, "alpha", **kwargs)


def test_late_event_has_new_seq_but_old_display_position(group, database):
    with database:
        first = inbox.accept(database, item(group, 10, usernames=("user1",)), now=5)
        older = inbox.accept(database, item(group, 2), now=6)
        assert not inbox.accept(database, item(group, 10), now=6)
        assert inbox.boundary(database, group) == older.seq > first.seq
        assert inbox.timeline(database, group, through=first.seq) == [first]
        assert inbox.timeline(database, group) == [older, first]
        assert inbox.timeline(database, group, after=first.seq) == [older]
        assert inbox.timeline(database, group, before_id="10") == [older]
        assert inbox.message(database, ConversationKey(group.chat_id, "4"), "2") is None


def test_edit_invalidates_turn_and_deletion_cannot_be_undone(group, database):
    with database:
        original = inbox.accept(database, item(group, 5), now=1)
        inbox.hold(database, [original], "turn", 100, priority=3)
        changed = inbox.accept(database, replace(original, version=2, text="beta"), now=5)
        assert changed.seq > original.seq and changed.received == 1
        assert not inbox.current(database, original)
        assert not database.execute("SELECT 1 FROM group_holds").fetchone()
        assert not inbox.accept(database, replace(original, version=1), now=6)
        assert inbox.message(database, group, "5") == changed
        inbox.remove(database, group.chat_id, "5", now=7)
        assert not inbox.current(database, changed)
        assert not inbox.accept(database, replace(original, version=3), now=9)
        assert inbox.deleted(database, group, "5")
        assert not inbox.timeline(database, group)
        inbox.remove(database, group.chat_id, "10", now=10)
        assert not inbox.accept(database, item(group, 10), now=15)


def test_pins_compete_within_hard_limits_and_expire(group, database):
    limits = inbox.Retention(topic=2, group=3, receipts=5, seconds=100, receipt_seconds=150)
    other = ConversationKey(group.chat_id, "4")

    def push(key, number):
        return inbox.accept(database, item(key, number), now=number, limits=limits)

    with database:
        first = push(group, 1)
        inbox.hold(database, [first], "turn", 200, priority=3)
        push(group, 2)
        last = push(group, 3)
        assert inbox.timeline(database, group) == [first, last]
        assert not inbox.accept(database, item(group, 2), now=4, limits=limits)
        inbox.hold(database, [last], "bookmark", 120, priority=1)
        assert not push(group, 5)
        for number in range(6, 15):
            push(other, number)
        assert len(inbox.timeline(database, group)) + len(inbox.timeline(database, other)) == 3
        assert inbox.current(database, first)
        assert database.execute("SELECT count(*) FROM group_receipts").fetchone()[0] == 5
        inbox.prune(database, now=190, limits=limits)
        assert inbox.timeline(database, group) == [first]
        assert not database.execute("SELECT 1 FROM group_receipts").fetchone()
        inbox.release(database, "turn")
        inbox.prune(database, now=191, limits=limits)
        assert not inbox.timeline(database, group)


def test_boot_prunes_expired_rows_and_preserves_receipts(group, database):
    with database:
        inbox.accept(database, item(group, 4), now=time() - 7 * 3600)
    db.init_db()
    assert not inbox.timeline(database, group)
    assert not inbox.accept(database, item(group, 4))
    with pytest.raises(ValueError):
        inbox.accept(database, item(group, -1))
