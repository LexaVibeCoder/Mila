"""Conservative segmentation, soft boundaries, exact coverage and hot-tail protection."""
from dataclasses import replace

from core.events import ConversationKey
from core.groups import episodes, inbox
from core.groups.tokens import count, encoded


def line(mid, author="101", parent="", **options):
    return episodes.Source(str(mid), 0, mid, author, "user", options.pop("sent", mid),
                           f"line-{mid}", str(parent), **options)


def test_separate_interleaved_branches_and_ambiguous_neighbour():
    key = ConversationKey("-10")
    shared = [line(1), line(2), line(3, "102", 1), line(4, "103", 2),
              line(5, "101"), line(6, "102")]
    fragments = episodes.segment(key, reversed(shared))
    assert [[e.mid for e in f.rows] for f in fragments] == [["1", "3", "6"], ["2", "4"], ["5"]]
    assert set(fragments[0].people.values()) == {"101", "102"}


def test_cross_visit_and_next_day_links():
    key = ConversationKey("-10")
    fragments = episodes.segment(key, [line(1), line(2, "102", 1, generation=2),
                                      line(3, "101", 2, generation=2, sent=86400)])
    assert len(fragments) == 3
    assert fragments[2].previous == fragments[1].id and fragments[1].previous == fragments[0].id
    assert fragments[2].gap
    assert fragments[2].packet()["messages"][0]["reply_to"] == "unavailable"


def test_split_on_exchanges_and_account_once():
    rows = tuple(replace(line(i, parent=i-1 if i%2 == 0 else ""), text="abc "*120) for i in range(1, 21))
    episode = episodes.Episode(ConversationKey("-10"), rows)
    cap = count(encoded(episodes.Episode(episode.key, rows[:6]).packet()))
    parts = list(episodes.split(episode, cap))
    assert len(parts) > 1
    assert [r for p in parts for r in p.rows] == list(rows)
    assert parts[1].nearby and parts[1].previous == parts[0].id
    assert all(count(encoded(p.packet())) <= cap for p in parts)
    assert parts[1].packet()["messages"][0]["context_only"]
    assert all(len(p.rows)%2 == 0 for p in parts)


def test_daytime_preserves_tail_and_held_rows(database, originals, enabled):
    rows = [originals(i, "text "*40, author=str(100+i)) for i in range(1, 26)]
    with database:
        inbox.hold(database, [rows[0]], "turn", 10000000000, priority=3)
    assert not episodes.plan(database, enabled.key)
    day = episodes.plan(database, enabled.key, hot=100, now=4000)
    assert day and all(1 < int(r.mid) <= 13 for task in day for r in task.rows)
    assert len(episodes.plan(database, enabled.key, night=True)) == 24
    with database:
        inbox.release(database, "turn")
    night = episodes.plan(database, enabled.key, through=4, night=True)
    assert [r.mid for p in night for r in p.rows] == ["1", "2", "3", "4"]
