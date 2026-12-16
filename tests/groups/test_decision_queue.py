"""Fairness and stale decision checks using an explicitly driven clock."""
import asyncio
from unittest.mock import AsyncMock, Mock

from core.events import ConversationKey, GroupEvent, GroupRoute
from core.groups import inbox, bookmarks
from core.groups.attention import Signal
from core.groups.policy import GroupOptions, configure_group, policy_for
from core.groups.queue import DecisionQueue
from core.presence import enter_dialog, enter_rest


def make(database, mid, *, topic="3", now=1000, album="", author="101"):
    key = ConversationKey("-10", topic)
    policy = policy_for(key)
    route = GroupRoute(key, "forum", "77")
    with database:
        event = inbox.accept(database, GroupEvent(
            key, str(mid), author, mid, f"line-{mid}", album_id=album), now=now)
    return Signal(policy, route, event, "background")


async def drain(queue):
    for _ in range(20):
        if not queue.running:
            return
        await asyncio.gather(*list(queue.running.values()), return_exceptions=True)
        await asyncio.sleep(0)
    raise AssertionError("queue did not drain")


async def test_two_slots_one_per_conversation_and_turn_lock_is_free(bot, enabled, database):
    configure_group("-10", GroupOptions(mode="active", topics=["3", "4", "5"]))
    gate, calls = asyncio.Event(), []
    queue = DecisionQueue(bot.groups, clock=lambda: 1000)

    async def decide(signal, state):
        assert not bot.messages.turn_lock.locked()
        calls.append(signal.event.message_id)
        await gate.wait()
        return "ignore"

    bot.groups.decide = decide
    for mid, topic in enumerate(("3", "3", "4", "5"), 1):
        queue.submit(make(database, mid, topic=topic))
    await asyncio.sleep(0)
    assert calls == ["1", "3"] and len(queue.running) == 2
    with database:
        database.execute("BEGIN IMMEDIATE")  # no database lock during the wait
    gate.set()
    await drain(queue)
    assert calls == ["1", "3", "4", "2"]
    assert queue.outcomes == {"ignore": 4}


async def test_album_is_one_event_without_double_history(bot, enabled, database):
    now = [1000]
    queue = DecisionQueue(bot.groups, clock=lambda: now[0])
    bot.groups.decide = AsyncMock(return_value="look")
    bot.groups.notify = Mock()
    queue.submit(make(database, 1, album="11"))
    queue.submit(make(database, 2, album="11"))
    assert not queue.running
    now[0] += 1
    queue.pump()
    await drain(queue)
    bot.groups.decide.assert_awaited_once()
    state = bot.groups.decide.await_args.args[1]
    assert not state["history"] and state["event"]["text"] == "line-1 line-2"
    assert bookmarks.windows(database, enabled.key, now=now[0])
    bot.groups.notify.assert_not_called()


async def test_focus_left_and_returned_discards_inflight_result(bot, enabled, database):
    gate = asyncio.Event()
    bot.groups.notify = Mock()

    async def delayed(*_):
        await gate.wait()
        return "reply"

    bot.groups.decide = delayed
    queue = DecisionQueue(bot.groups, clock=lambda: 1000)
    queue.submit(make(database, 1))
    await asyncio.sleep(0)
    enter_dialog("201", journal=False)
    enter_rest(journal=False)
    gate.set()
    await drain(queue)
    bot.groups.notify.assert_not_called()
    assert queue.outcomes == {"focus_changed": 1}


async def test_overload_preserves_history_and_delete_cancels(bot, enabled, database):
    now = [1000]
    queue = DecisionQueue(bot.groups, clock=lambda: now[0])
    bot.groups.decide = AsyncMock(return_value="reply")
    bot.groups.notify = Mock()
    for mid in range(1, 68):
        queue.submit(make(database, mid))
    assert len(queue.queues[enabled.key]) <= 64
    now[0] += 11
    queue.submit(make(database, 68, now=now[0]))
    with database:
        inbox.remove(database, "-10", "68", now=now[0])
    await drain(queue)
    assert queue.outcomes["capacity"] and queue.outcomes["expired"]
    assert queue.outcomes["cancelled"]
    assert len(inbox.timeline(database, enabled.key)) == 67
    bot.groups.notify.assert_not_called()
