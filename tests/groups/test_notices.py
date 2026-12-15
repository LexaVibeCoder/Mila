"""One waiting conversation per topic and no accidental replay of shown sources."""
from dataclasses import replace

import pytest

from core.events import ConversationKey, GroupEvent, GroupRoute
from core.groups import dispatch, inbox
from core.groups.attention import Signal
from core.groups.notices import Notices
from core.groups.policy import GroupOptions, configure_group, policy_for


@pytest.fixture
def queue(enabled, bot):
    configure_group("-10", GroupOptions(mode="active", topics=["3", "4"], providers=["main"]))
    now = [1000]
    return Notices(bot.groups, clock=lambda: now[0]), now


def signal(database, mid, *, topic="3", author="101", direct=False, parent="", now=1000):
    key = ConversationKey("-10", topic)
    policy = policy_for(key)
    route = GroupRoute(key, "forum", "77", "alpha", "topic", can_send=True)
    with database:
        event = inbox.accept(database, GroupEvent(key, str(mid), author, mid, f"line-{mid}",
                             mentions=("42",) if direct else (), parent_id=parent), now=now)
    return Signal(policy, route, event, "mention" if direct else "liquid")


def test_merge_priority_and_concurrent_arrivals(database, queue, bot):
    notices, now = queue
    line = signal(database, 1)
    assert notices.enqueue(line) == "queued"
    assert notices.enqueue(line) == "duplicate"
    notices.enqueue(signal(database, 2, topic="4"))
    assert notices.enqueue(signal(database, 3, direct=True)) == "merged"
    assert not notices.take()
    now[0] += 2
    notice = notices.take()
    assert [s.event.message_id for s in notice.signals] == ["1", "3"]
    assert notice.primary.reason == "mention"
    assert notice.valid(bot.groups, now[0])
    _, packet = dispatch.preview(bot.groups, notice, {})
    assert packet["new_count"] == 2
    assert [row["trigger"] for row in packet["lines"]] == [False, True]
    notices.enqueue(signal(database, 4, direct=True, now=now[0]))
    notices.finish(notice, "silence")
    assert not notice.valid(bot.groups, now[0])
    now[0] += 5
    assert notices.take().key.topic_id == "4"
    assert not notices.take()
    now[0] += 25
    assert notices.take().primary.event.message_id == "4"


def test_invalidated_and_expired_sources_do_not_hide_fresh_ones(database, queue, bot):
    notices, now = queue
    event = signal(database, 1)
    notices.enqueue(event)
    notices.enqueue(signal(database, 2, direct=True))
    notices.enqueue(signal(database, 3, direct=True, author="102"))
    with database:
        inbox.remove(database, "-10", "2", now=1001)
    now[0] += 122
    notice = notices.take()
    assert [s.event.message_id for s in notice.signals] == ["3"]
    with database:
        inbox.accept(database, replace(notice.primary.event, version=1, mentions=()), now=now[0])
    assert not notice.valid(bot.groups, now[0])
    notices.finish(notice, "cancelled")
    assert not notices.take()
    assert not database.execute("SELECT 1 FROM group_holds").fetchone()


def test_silence_pause_suppresses_only_same_chain_and_no_timer_retry(database, queue):
    notices, now = queue
    notices.enqueue(signal(database, 1))
    now[0] += 2
    assert not notices.take(busy=True)
    notices.finish(notices.take(), "silence")
    assert notices.enqueue(signal(database, 2, parent="1")) == "silence_pause"
    assert notices.enqueue(signal(database, 3, direct=True, parent="1")) == "queued"
    now[0] += 2
    notice = notices.take(busy=True)
    assert notice.primary.event.message_id == "3"
    notices.finish(notice, "requeue")
    now[0] += 30
    retried = notices.take()
    assert retried.expires == notice.expires
    notices.finish(retried, "silence")
    now[0] += 301
    assert not notices.take()
