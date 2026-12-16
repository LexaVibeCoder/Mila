"""Small, expiring references to connected parts of the temporary inbox."""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass

from core.events import ConversationKey, GroupEvent
from core.groups import inbox

TTL = 7200
NEAR = 90
WINDOW = 8
MAX_WINDOWS = 3


def install(conn):
    """No copies of participant text are stored in bookmarks."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_bookmarks (
            id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, topic_id TEXT NOT NULL,
            focus_id TEXT NOT NULL, source_ids TEXT NOT NULL, created REAL NOT NULL,
            expires REAL NOT NULL, reason TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_bookmarks_topic ON group_bookmarks(chat_id, topic_id, expires);
    """)


def chain(conn, event: GroupEvent, depth: int = 4) -> list[GroupEvent]:
    """Walk known reply parents as far as the event snapshot permits."""
    rows = [event]
    while rows[-1].parent_id and len(rows) <= depth:
        parent = inbox.message(conn, event.key, rows[-1].parent_id)
        if (not parent or parent.seq >= event.seq
                or int(parent.message_id) >= int(rows[-1].message_id)):
            break
        rows.append(parent)
    return list(reversed(rows))


def thread_id(conn, event: GroupEvent) -> str:
    """Link by reply ancestor, then by a still-live explicitly connected window."""
    first = chain(conn, event)[0]
    return first.parent_id or first.message_id


@dataclass(frozen=True)
class Window:
    id: str
    focus: str
    sources: list[GroupEvent]
    created: float
    expires: float
    reason: str


def windows(conn, key: ConversationKey, *, now=None) -> list[Window]:
    """Resolve references at read time so edits replace text and deletions disappear."""
    now = time.time() if now is None else now
    result = []
    for row in conn.execute("""
        SELECT * FROM group_bookmarks WHERE chat_id=? AND topic_id=? AND expires>? ORDER BY created, rowid
    """, (*key.ids, now)):
        items = [e for mid in json.loads(row["source_ids"]) if (e := inbox.message(conn, key, mid))]
        if any(e.message_id == row["focus_id"] for e in items):
            result.append(Window(row["id"], row["focus_id"], items, row["created"],
                                 row["expires"], row["reason"]))
    return result


def _discard(conn, owner):
    inbox.release(conn, owner)
    conn.execute("DELETE FROM group_bookmarks WHERE id=?", (owner,))


def prune(conn, now=None):
    """Expire windows even in a quiet conversation."""
    now = time.time() if now is None else now
    for (owner,) in conn.execute("""
        SELECT id FROM group_bookmarks b WHERE expires<=? OR NOT EXISTS (
            SELECT 1 FROM group_inbox i WHERE i.chat_id=b.chat_id AND i.message_id=b.focus_id
        )
    """, (now,)).fetchall():
        _discard(conn, owner)


def _related(conn, event, window):
    prior = [row for row in window.sources if row.seq < event.seq and int(row.message_id) < int(event.message_id)]
    if not prior:
        return 0
    links = {e.message_id for e in chain(conn, event)} | {event.parent_id}
    if any(row.message_id in links or (row.parent_id and row.parent_id in links) for row in prior):
        return 2
    if event.parent_id:
        return 0  # An explicit unrelated branch overrides proximity.
    if (0 <= event.sent - prior[-1].sent <= NEAR and event.seq - prior[-1].seq <= WINDOW
            and event.author_id in {e.author_id for e in prior}):
        return 1
    return 0


def _save(conn, window, events):
    ordered = sorted({e.message_id: e for e in events}.values(), key=lambda e: int(e.message_id))
    keep = {ordered[0].message_id, window.focus}
    for row in reversed(ordered):
        if len(keep) == WINDOW:
            break
        keep.add(row.message_id)
    rows = [r for r in ordered if r.message_id in keep]
    inbox.release(conn, window.id)
    conn.execute("INSERT OR REPLACE INTO group_bookmarks VALUES(?,?,?,?,?,?,?,?)", (
        window.id, *rows[0].key.ids, window.focus, json.dumps([r.message_id for r in rows]),
        window.created, window.expires, window.reason,
    ))
    inbox.hold(conn, rows, window.id, window.expires, priority=1)


def mark(conn, event: GroupEvent, *, now=None) -> None:
    """Create or merge a look, protecting the origin for at most two hours."""
    now = time.time() if now is None else now
    prune(conn, now)
    if not inbox.current(conn, event):
        return
    base = chain(conn, event)
    prior = inbox.timeline(conn, event.key, through=event.seq - 1, before_id=event.message_id, limit=3)
    neighbors = [row for row in prior if 0 <= event.sent - row.sent <= NEAR
                 and (not row.parent_id or row.parent_id == event.parent_id)]
    matched = [w for w in windows(conn, event.key, now=now) if _related(conn, event, w)]
    if matched:
        window = matched[0]
        for old in matched:
            base.extend(old.sources)
            _discard(conn, old.id)
    else:
        window = Window(uuid.uuid4().hex, event.message_id, [], now, now + TTL,
                        "reply" if event.parent_id else "nearby")
    _save(conn, window, neighbors + base)
    for old in windows(conn, event.key, now=now)[:-MAX_WINDOWS]:
        _discard(conn, old.id)


def extend(conn, event: GroupEvent, *, now=None):
    """Add a subsequent connected line without promoting a bookmark to an invitation."""
    current = windows(conn, event.key, now=now)
    for window in sorted(current, key=lambda w: _related(conn, event, w), reverse=True):
        if _related(conn, event, window):
            _save(conn, window, [*window.sources, event])
            break


def anchors(conn, event: GroupEvent, *, now=None) -> tuple[GroupEvent, ...]:
    """Offer the most relevant origin and its follow-ups, without the current message."""
    choices = [(score, w) for w in windows(conn, event.key, now=now)
               if (score := _related(conn, event, w))]
    if choices:
        window = max(choices, key=lambda pair: (pair[0], pair[1].created))[1]
        return tuple(r for r in window.sources if r.seq < event.seq and int(r.message_id) < int(event.message_id))
    if event.parent_id:
        return ()
    # Fall back to the last exchange only for the same participant.
    recent = inbox.timeline(conn, event.key, through=event.seq - 1, before_id=event.message_id)
    for row in reversed(recent):
        if event.sent - row.sent > TTL:
            break
        if row.author_id == event.author_id and row.parent_id:
            parent = inbox.message(conn, event.key, row.parent_id)
            if parent and parent.author_kind == "self" and parent.seq < event.seq:
                return parent, row
        if row.author_kind == "self" and row.parent_author == event.author_id:
            return tuple(chain(conn, row)[-2:])
    return ()
