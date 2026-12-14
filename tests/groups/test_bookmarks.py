"""A look retains links, not a second archive or an invitation."""
from dataclasses import replace

from core.events import GroupEvent, GroupRoute
from core.groups import bookmarks, inbox, liquid
from core.groups.attention import Signal


def test_recover_ignored_origin_after_scroll_and_correct_it(database, enabled, bot):
    key = enabled.key
    limits = inbox.Retention(topic=9)
    with database:
        first = inbox.accept(database, GroupEvent(key, "1", "101", 1, "origin"), now=1, limits=limits)
        look = inbox.accept(database, GroupEvent(key, "2", "102", 2, "plan", parent_id="1"),
                            now=2, limits=limits)
        bookmarks.mark(database, look, now=2)
        for i in range(3, 20):
            inbox.accept(database, GroupEvent(key, str(i), "103", i, "other"), now=i, limits=limits)
        end = inbox.accept(database, GroupEvent(key, "20", "101", 20, "later", parent_id="2"),
                           now=20, limits=limits)
        anchors = bookmarks.anchors(database, end, now=20)
        assert anchors == (first, look)
        signal = Signal(enabled, GroupRoute(key, "forum", "77"), end, "background")
        state = liquid.build_state(database, signal, bot.me, anchors=anchors)
        assert sorted(r["text"] for r in state["anchors"]) == ["origin", "plan"]
        inbox.accept(database, replace(first, text="corrected", version=1), now=21, limits=limits)
        assert bookmarks.windows(database, key, now=21)[0].sources[0].text == "corrected"
        assert first not in bookmarks.anchors(database, end, now=21)
        inbox.remove(database, key.chat_id, "1", now=22)
        assert len(bookmarks.windows(database, key, now=22)[0].sources) == 1
        inbox.remove(database, key.chat_id, "2", now=23)
        bookmarks.prune(database, 23)
        assert not bookmarks.windows(database, key, now=23)
        assert not database.execute("SELECT 1 FROM group_holds").fetchone()
        assert not database.execute("SELECT 1 FROM chunks").fetchone()


def test_nearby_look_does_not_extend_expiry_or_grow_without_limit(database, group):
    with database:
        for i in range(1, 15):
            event = inbox.accept(database, GroupEvent(group, str(i), "101", i, "line"), now=i)
            bookmarks.extend(database, event, now=i)
            bookmarks.mark(database, event, now=i)
        window, = bookmarks.windows(database, group, now=20)
        assert len(window.sources) == 8
        assert window.sources[0].message_id == "1"
        assert window.expires == 1 + bookmarks.TTL
        unrelated = inbox.accept(database, GroupEvent(group, "21", "101", 21, "next", parent_id="19"), now=21)
        assert not bookmarks.anchors(database, unrelated, now=21)
        for i in range(22, 27):
            event = inbox.accept(database, GroupEvent(group, str(i), str(i), i, "separate"), now=i)
            bookmarks.mark(database, event, now=i)
        assert len(bookmarks.windows(database, group, now=30)) == 3
        bookmarks.prune(database, 30 + bookmarks.TTL)
        assert not database.execute("SELECT 1 FROM group_holds").fetchone()
