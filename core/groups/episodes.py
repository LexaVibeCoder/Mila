"""Segment displayed originals into independently resumable, attributed episodes."""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from datetime import datetime

from core.events import ConversationKey
from core.groups.tokens import count, encoded
from core.local_time import local_zone

PAUSE = 20 * 60
NEAR = 90
HOT_LIMIT = 12_000
SLICE_LIMIT = 4_000


def install(conn):
    """Coverage belongs to the exact source revision, separate from model output."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_episodes (
            id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, topic_id TEXT NOT NULL,
            version INTEGER NOT NULL, started INTEGER NOT NULL, ended INTEGER NOT NULL,
            previous_id TEXT, gap INTEGER NOT NULL, status TEXT NOT NULL,
            participants TEXT NOT NULL, published REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_episode_topic ON group_episodes(chat_id,topic_id,ended);
        CREATE TABLE IF NOT EXISTS group_episode_sources (
            episode_id TEXT NOT NULL REFERENCES group_episodes(id) ON DELETE CASCADE,
            chat_id TEXT NOT NULL, topic_id TEXT NOT NULL, message_id TEXT NOT NULL,
            version INTEGER NOT NULL, ordinal INTEGER NOT NULL, covered INTEGER NOT NULL,
            PRIMARY KEY(episode_id,message_id)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_covered_source
            ON group_episode_sources(chat_id,message_id,version) WHERE covered=1;
    """)


@dataclass(frozen=True, slots=True)
class Source:
    mid: str
    version: int
    seq: int
    author: str
    actor: str
    sent: int
    text: str
    parent: str = ""
    generation: int | None = None
    audience: int = 0
    direct: bool = False
    forwarded: bool = False
    quoted: bool = False
    automatic: bool = False
    own: bool = False

    @property
    def ref(self):
        return self.mid, self.version

    @property
    def eligible(self):
        return self.actor == "user" and not (self.quoted or self.forwarded or self.automatic or self.own)


def original(row):
    """Keep immutable local originals until the candidate is verified and staged."""
    return Source(row["message_id"], row["version"], row["read_seq"], row["author_id"],
                  row["author_kind"], row["sent"], row["content"], row["parent_id"],
                  row["generation"], row["audience_version"], bool(row["direct"]),
                  bool(row["forwarded"]), bool(row["quoted"]), bool(row["automatic"]),
                  bool(row["outgoing"]))


@dataclass(frozen=True)
class Episode:
    key: ConversationKey
    rows: tuple[Source, ...]
    nearby: tuple[Source, ...] = ()
    previous: str | None = None
    gap: bool = False

    @property
    def id(self):
        identity = [self.key.ids, [r.ref for r in self.rows]]
        return uuid.uuid5(uuid.NAMESPACE_OID, encoded(identity)).hex

    @property
    def sources(self):
        return {f"m{i}": r for i, r in enumerate((*self.nearby, *self.rows), 1)}

    @property
    def people(self):
        authors = dict.fromkeys(r.author for r in self.sources.values() if r.author)
        return {f"p{i}": uid for i, uid in enumerate(authors, 1)}

    def packet(self):
        """One local name per actor. No real identifiers or unchecked display names."""
        labels = {row.mid: label for label, row in self.sources.items()}
        actors = {uid: label for label, uid in self.people.items()}
        items = []
        for label, row in self.sources.items():
            line = {"ref": label, "author": actors.get(row.author, "unknown"),
                    "role": row.actor, "at": datetime.fromtimestamp(row.sent, local_zone()).isoformat(),
                    "text": row.text}
            if row.parent:
                line["reply_to"] = labels.get(row.parent, "unavailable")
            for flag in ("direct", "quoted", "forwarded", "automatic"):
                if getattr(row, flag):
                    line[flag] = True
            if row in self.nearby:
                line["context_only"] = True
            items.append(line)
        return {"gap": self.gap, "continuation": bool(self.previous), "messages": items}


def _related(previous, row):
    return (0 <= row.sent - previous.sent <= PAUSE and row.generation == previous.generation
            and row.audience == previous.audience)


def segment(key, rows, previous=None):
    """Build explicit chains first, then attach unambiguous nearby lines by the same actors."""
    previous = previous or {}
    ordered = sorted(rows, key=lambda e: int(e.mid))
    parents = {row.parent for row in ordered if row.parent}
    threads, ids, links = [], {}, {}
    for row in ordered:
        index = ids.get(row.parent)
        if index is not None and _related(threads[index][-1], row):
            threads[index].append(row)
        else:
            nearby = []
            if not row.parent and row.mid not in parents:
                for i, thread in enumerate(threads):
                    if (row.author and _related(thread[-1], row) and row.sent - thread[-1].sent <= NEAR
                            and any(prior.author == row.author for prior in thread[-6:])):
                        nearby.append(i)
            if len(nearby) == 1:
                index = nearby[0]
                threads[index].append(row)
            else:
                index = len(threads)
                threads.append([row])
                if row.parent:
                    links[index] = (ids.get(row.parent), previous.get(row.parent))
        ids[row.mid] = index
    result = []
    for i, thread in enumerate(threads):
        parent, saved = links.get(i, (None, None))
        link = result[parent].id if parent is not None else saved
        gap = bool(thread[0].parent and thread[0].parent not in {r.mid for r in thread})
        result.append(Episode(key, tuple(thread), previous=link, gap=gap))
    return result


def split(episode, limit=SLICE_LIMIT):
    """Cut near an exchange boundary. Neighbours are context, never double coverage."""
    pending = list(episode.rows)
    prior = list(episode.nearby)
    previous = episode.previous
    gap = episode.gap
    while pending:
        stop = 0
        while stop < len(pending):
            part = Episode(episode.key, tuple(pending[:stop+1]), tuple(prior), previous, gap)
            if count(encoded(part.packet())) > limit:
                if not stop and prior:
                    prior = prior[1:]
                    continue
                break
            stop += 1
        if not stop:
            # Leave an overlong unsplittable original uncovered for explicit handling.
            return
        if stop < len(pending) and stop > 1 and pending[stop].parent == pending[stop-1].mid:
            stop -= 1
        part = Episode(episode.key, tuple(pending[:stop]), tuple(prior), previous, gap)
        yield part
        prior, pending = pending[max(0, stop-2):stop], pending[stop:]
        previous, gap = part.id, True


def sources(conn, key, *, through=None, uncovered=False, session=None):
    """Load displayed evidence in one topic, including late arrivals below old Telegram IDs."""
    sql = """
        SELECT m.*,c.content FROM group_message_meta m JOIN chunks c USING(chunk_id)
        WHERE m.chat_id=? AND m.topic_id=? AND m.service=0 AND m.redacted=0
        AND NOT EXISTS (SELECT 1 FROM group_receipts r WHERE r.chat_id=m.chat_id
            AND r.message_id=m.message_id AND (r.deleted OR r.version>m.version))
        AND NOT EXISTS (SELECT 1 FROM users WHERE user_id=m.author_id AND relationship_type='blocked')
    """
    args = list(key.ids)
    if through is not None:
        sql += " AND m.read_seq<=?"
        args.append(through)
    if session is not None:
        sql += """ AND EXISTS (SELECT 1 FROM group_night_sources s WHERE s.session=?
            AND s.chunk_id=m.chunk_id AND s.version=m.version AND s.read_seq=m.read_seq)"""
        args.append(session)
    if uncovered:
        sql += """ AND NOT EXISTS (SELECT 1 FROM group_episode_sources s WHERE s.chat_id=m.chat_id
          AND s.message_id=m.message_id AND s.version=m.version AND s.covered=1)"""
    return [original(row) for row in conn.execute(sql + " ORDER BY m.read_seq", args)]


def plan(conn, key, *, night=False, through=None, hot=HOT_LIMIT, limit=SLICE_LIMIT, now=None, session=None):
    """Produce oldest work first. Daytime keeps a live tail and questions available."""
    now = time.time() if now is None else now
    rows = sources(conn, key, through=through, uncovered=True, session=session)
    total = sum(count(row.text) for row in rows)
    if not rows or not night and total <= hot:
        return []
    held = {r[0] for r in conn.execute("""
        SELECT message_id FROM group_holds WHERE chat_id=? AND priority>=3 AND until>?
    """, (key.chat_id, now))}
    links = dict(conn.execute("""
        SELECT message_id,episode_id FROM group_episode_sources WHERE chat_id=? AND topic_id=? AND covered=1
    """, key.ids))
    tail = {r.mid for r in rows[-12:]}
    tasks = []
    continuations = {}
    for episode in segment(key, rows, links):
        previous = continuations.get(episode.previous, episode.previous)
        for part in split(Episode(key, episode.rows, previous=previous, gap=episode.gap), limit):
            if any(row.mid in held for row in part.rows):
                break
            if not night and (any(row.mid in tail for row in part.rows) or
                              now-part.rows[-1].sent < PAUSE or part.rows[-1].text.rstrip().endswith("?")):
                break
            tasks.append(part)
            continuations[episode.id] = part.id
            total -= sum(count(r.text) for r in part.rows)
            if not night and total <= hot:
                return tasks
    return tasks


def stored(conn, episode_id: str) -> Episode | None:
    """Rehydrate a published fragment only from its exact, still-valid originals."""
    from core.groups.audience import source
    row = conn.execute("SELECT * FROM group_episodes WHERE id=? AND status='published'", (episode_id,)).fetchone()
    if not row:
        return None
    key = ConversationKey(row["chat_id"], row["topic_id"])
    lines, nearby = [], []
    for ref in conn.execute("SELECT * FROM group_episode_sources WHERE episode_id=? ORDER BY ordinal", (episode_id,)):
        raw = source(conn, key, ref["message_id"], ref["version"])
        if not raw:
            return None
        (lines if ref["covered"] else nearby).append(original(raw))
    return Episode(key, tuple(lines), tuple(nearby), row["previous_id"], bool(row["gap"])) if lines else None
