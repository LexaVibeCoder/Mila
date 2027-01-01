"""Consolidate verified findings into a versioned agenda for a single conversation."""
from __future__ import annotations

import time

from core.groups import analysis, audience, facts, summaries
from core.groups.tokens import shorten

KINDS = {"decision", "promise", "cancelled", "completed"}


def install(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_agenda (
            item_id TEXT PRIMARY KEY REFERENCES group_items(id) ON DELETE CASCADE,
            chat_id TEXT NOT NULL, topic_id TEXT NOT NULL, actor TEXT NOT NULL,
            own INTEGER NOT NULL, finding TEXT NOT NULL, sent INTEGER NOT NULL, due TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_group_agenda ON group_agenda(chat_id,topic_id,sent);
    """)


def load(conn, episode):
    """Only use findings for the current publication of this exact set of originals."""
    items = conn.execute("""
        SELECT i.body FROM group_items i JOIN group_episodes e ON e.id=i.episode_id
        WHERE i.episode_id=? AND i.kind='summary' AND i.version=e.version
        AND i.status='current' AND e.status='published' ORDER BY i.rowid
    """, (episode.id,))
    return summaries.Summary(items=[summaries.Finding.model_validate_json(i[0]) for i in items])


def _previous(conn, episode, finding, sources):
    """Never close unrelated promises by a namesake, or infer a link from proximity."""
    parents = {episode.sources[finding.updates].mid} if finding.updates else {r.parent for r in sources if r.parent}
    candidates = []
    for row in conn.execute("""
        SELECT a.item_id,a.actor,g.kind,g.body,e.message_id FROM group_agenda a
        JOIN group_items g ON a.item_id=g.id JOIN memory_evidence e ON e.item_id=g.id
        WHERE a.chat_id=? AND a.topic_id=? AND g.status='open' AND g.manual=0
        AND e.revoked=0 AND a.sent<=? AND e.item_kind=g.kind
    """, (*episode.key.ids, min(s.sent for s in sources))):
        if row["kind"] == "plan" and (row["actor"] != sources[0].author or finding.kind == "decision"):
            continue
        if row["kind"] == "agreement" and finding.kind == "promise":
            continue
        if row["message_id"] in parents or (not parents and row["actor"] == sources[0].author
                                          and row["body"].split(" · ")[0].casefold() == finding.text.casefold()):
            candidates.append(row["item_id"])
    return candidates[0] if len(set(candidates)) == 1 else None


def _recipient(conn, episode, row):
    """Only an explicit one-to-one reply by Mila can carry her own task into a DM."""
    if not row.own or not row.parent:
        return None
    r = conn.execute("""
        SELECT author_id,version FROM group_message_meta WHERE chat_id=? AND topic_id=? AND message_id=?
        AND author_kind='user' AND NOT (outgoing OR quoted OR forwarded OR automatic)
    """, (*episode.key.ids, row.parent)).fetchone()
    if r and audience.source(conn, episode.key, row.parent, r["version"]):
        return r["author_id"], (row.parent, r["version"])
    return None


def publish(conn, policy, episode, summary, *, now=None):
    """Replay-safe changes, in Telegram order, including decisions in the same episode."""
    now = time.time() if now is None else now
    record = conn.execute("SELECT version FROM group_episodes WHERE id=? AND status='published'",
                          (episode.id,)).fetchone()
    if (not record or not analysis.valid(conn, policy, episode) or
            load(conn, episode) != summaries.check(episode, summary)):
        return False
    version = record[0]
    changes = [(i, f) for i, f in enumerate(summary.items) if f.kind in KINDS]
    changes.sort(key=lambda pair: min(int(episode.sources[k].mid) for k in pair[1].evidence))
    for index, finding in changes:
        item_id = f"agenda.{episode.id}.{version}.{index}"
        if conn.execute("SELECT 1 FROM group_items WHERE id=?", (item_id,)).fetchone():
            continue
        sources = [episode.sources[tag] for tag in finding.evidence]
        actor = sources[0]
        if (not all((r.eligible or r.own and not (r.forwarded or r.quoted or r.automatic))
                    and r in episode.rows for r in sources) or finding.kind == "promise" and not finding.date and not actor.own):
            continue
        # The visit extractor may have already registered this exact own statement.
        # Do not publish a second, competing agenda item at night.
        proposed=finding.text + (" · " + finding.date if finding.date else "")
        if actor.own and conn.execute("""SELECT 1 FROM group_agenda a JOIN group_items i ON i.id=a.item_id
            JOIN memory_evidence e ON e.item_id=i.id AND e.item_version=i.version
            WHERE a.chat_id=? AND a.topic_id=? AND a.own=1 AND a.item_id LIKE 'working.%'
            AND e.message_id=? AND e.source_version=? AND e.revoked=0 AND i.body=?""",
            (*episode.key.ids,actor.mid,actor.version,proposed)).fetchone():
            continue
        previous = _previous(conn, episode, finding, sources)
        closing = finding.kind in ("completed", "cancelled")
        if previous:
            conn.execute("UPDATE group_items SET status=? WHERE id=?",
                         (finding.kind if closing else "superseded", previous))
        until = None if actor.own and finding.kind == "promise" else facts._expiry(finding.date)
        status = finding.kind if closing else ("expired" if until and until <= now else "open")
        kind = "plan" if finding.kind == "promise" else "agreement"
        body = finding.text + (" · " + finding.date if finding.date else "")
        subject = actor.author if not actor.own and kind == "plan" else ""
        conn.execute("""
            INSERT INTO group_items(id,kind,subject,version,body,created,valid_until,status,replaces,episode_id)
            VALUES(?,?,?,?,?,?,?,?,?,?)
        """, (item_id, kind, subject, version, body, now, until, status, previous, episode.id))
        conn.execute("INSERT INTO group_agenda VALUES(?,?,?,?,?,?,?,?)",
                     (item_id, *episode.key.ids, actor.author, actor.own, finding.kind, actor.sent, finding.date))
        refs = [r.ref for r in sources]
        recipient = _recipient(conn, episode, actor) if kind == "plan" else None
        audience.prove(conn, kind, item_id, version, episode.key, refs, scope="topic", valid_until=until)
        if recipient:
            audience.prove(conn, kind, item_id, version, episode.key, [*refs, recipient[1]],
                           scope="participants", participants=[recipient[0]], valid_until=until)
    conn.execute("""
        UPDATE group_items SET status='expired' WHERE status='open' AND valid_until<=?
        AND id IN (SELECT item_id FROM group_agenda WHERE chat_id=? AND topic_id=?)
    """, (now, *episode.key.ids))
    return True


def current(conn, policy, *, now=None, limit=8):
    target = audience.Audience(policy)
    result = []
    for row in conn.execute("""
        SELECT a.*,i.kind,i.body,i.valid_until,i.status,i.replaces,m.public_name
        FROM group_agenda a JOIN group_items i ON i.id=a.item_id
        LEFT JOIN chat_members m ON a.chat_id=m.chat_id AND m.user_id=a.actor
        WHERE a.chat_id=? AND a.topic_id=? AND i.status='open' ORDER BY a.sent DESC,a.rowid DESC
    """, policy.key.ids):
        if audience.allowed(conn, target, row["kind"], row["item_id"], now=now):
            result.append(dict(row))
            if len(result) >= limit:
                break
    return result


def brief(conn, policy, grants):
    """Current outcomes, without obsolete plans or local labels from an earlier prompt."""
    result = []
    for row in current(conn, policy, limit=3):
        name = "Мила" if row["own"] else shorten(row["public_name"] or "участник", 50)
        prefix = "Решение" if row["kind"] == "agreement" else f"Обещание ({name})"
        suffix = ""
        if row["own"] and row["due"]:
            from core.local_time import now_local
            if row["due"] < now_local().date().isoformat():
                suffix = " (просрочено)"
        result.append(f"{prefix}: " + shorten(row["body"], 180) + suffix)
        grants.append((row["kind"], row["item_id"]))
    for row in conn.execute("""
        SELECT i.id,i.body,e.gap FROM group_items i JOIN group_episodes e ON e.id=i.episode_id
        WHERE e.chat_id=? AND e.topic_id=? AND i.kind='summary' AND e.status='published'
        AND i.status='current' AND i.version=e.version ORDER BY e.ended DESC,i.rowid DESC LIMIT 10
    """, policy.key.ids):
        item = summaries.Finding.model_validate_json(row["body"])
        if item.kind not in ("topic", "open", "boundary"):
            break
        if audience.allowed(conn, audience.Audience(policy), "summary", row["id"]):
            result.append(("Фрагмент с пропусками. " if row["gap"] else "") + shorten(item.text, 160))
            grants.append(("summary", row["id"]))
            break
    return result


def originals(conn, policy, item_id):
    """Resolve historical disagreements using still-visible originals, even after closure."""
    target = audience.Audience(policy)
    result = []
    for r in conn.execute("""
        SELECT DISTINCT m.chunk_id FROM memory_evidence e JOIN group_message_meta m
        ON m.chat_id=e.chat_id AND m.topic_id=e.topic_id AND m.message_id=e.message_id
        AND m.version=e.source_version
        WHERE e.item_id=? AND e.chat_id=? AND e.topic_id=? AND e.revoked=0 AND e.retained=0
    """, (item_id, *policy.key.ids)):
        if audience.allowed(conn, target, "message", r[0]):
            result.append(r[0])
    return result
