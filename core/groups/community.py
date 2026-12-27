"""Conservative group type derived from witnessed exchanges, never Liquid's own votes."""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections import defaultdict
from datetime import datetime
from typing import Literal

from pydantic import Field

from core.contact_boundary import do_not_contact
from core.events import ConversationKey
from core.groups import analysis, audience
from core.groups.policy import policy_for
from core.groups.tokens import encoded, shorten
from core.local_time import local_zone

DAY = 86400
WINDOW = 14 * DAY
STALE = 30 * DAY


class Norm(analysis.Strict):
    topic: str
    description: str = Field(max_length=160)
    restrict: bool


class Verdict(analysis.Strict):
    group_class: Literal["unknown", "close_circle", "ordinary"]
    sufficient: bool
    reason: str = Field(min_length=1, max_length=300)
    evidence: list[str] = Field(max_length=12)
    contradictions: list[str] = Field(max_length=12)
    norms: list[Norm] = Field(max_length=12)


def install(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_observations (
            chat_id TEXT NOT NULL, day TEXT NOT NULL, user_id TEXT NOT NULL, last_seen REAL NOT NULL,
            PRIMARY KEY(chat_id,day,user_id)
        );
        CREATE INDEX IF NOT EXISTS idx_observations_since ON group_observations(last_seen);
        CREATE TABLE IF NOT EXISTS group_assessment (
            chat_id TEXT PRIMARY KEY REFERENCES group_profiles(chat_id) ON DELETE CASCADE,
            version INTEGER NOT NULL, snapshot TEXT NOT NULL, night TEXT NOT NULL, evaluated REAL NOT NULL,
            proposal TEXT NOT NULL, streak INTEGER NOT NULL, seen TEXT NOT NULL, roster TEXT NOT NULL,
            total INTEGER NOT NULL, metrics TEXT NOT NULL, reason TEXT NOT NULL, evidence TEXT NOT NULL,
            contradictions TEXT NOT NULL, norms TEXT NOT NULL, last_support REAL
        );
        CREATE TABLE IF NOT EXISTS group_boundaries (
            chat_id TEXT NOT NULL, topic_id TEXT NOT NULL, changed REAL NOT NULL,
            PRIMARY KEY(chat_id,topic_id),
            FOREIGN KEY(chat_id,topic_id) REFERENCES group_topics(chat_id,topic_id) ON DELETE CASCADE
        );
    """)
    from core.groups import initiative
    initiative.install(conn)


def _day(at):
    return datetime.fromtimestamp(at, local_zone()).date().isoformat()


def observe(conn, event, me):
    """Observe one person/day. A direct, unquoted stop takes effect before another decision."""
    from core.groups import attention, audit, focus, initiative, notices
    if not event.candidate or event.author_kind != "user":
        return False
    conn.execute("INSERT OR REPLACE INTO group_observations VALUES(?,?,?,?)",
                 (event.key.chat_id, _day(event.received), event.author_id, event.received))
    addressed = (attention.mentions_account(event, me) or event.parent_author == str(me.id)
                 or re.match(r"(?i)^\s*мила\b", event.text or ""))
    text = event.text or ""
    if attention.mentions_account(event, me) and text.startswith("@"):
        # A reply to Mila addressing @someone_else is not a request for Mila.
        names = getattr(me, "usernames", None)
        aliases = getattr(names, "active_usernames", ()) or (getattr(names, "editable_username", ""),)
        prefix = re.match(r"^@(\w+)[, !]+", text)
        if prefix and prefix[1].casefold() in {name.casefold() for name in aliases if name}:
            text = text[prefix.end():]
    if (not addressed or event.quoted or event.forwarded or event.automatic or
            not do_not_contact(text, group=True) or not audience.member(conn, event.key.chat_id, event.author_id)):
        initiative.remember(conn, event)
        return False
    conn.execute("INSERT OR REPLACE INTO group_boundaries VALUES(?,?,?)", (*event.key.ids, time.time()))
    audit.finish_waiting(conn, event.key.chat_id, reason="boundary", topic_id=event.key.topic_id)
    notices.purge(conn, event.key.chat_id, key=event.key)
    active = conn.execute("SELECT generation FROM presence_state WHERE id=1 AND focus_chat_id=? "
                          "AND focus_topic_id=?", event.key.ids).fetchone()
    if active:
        focus.close_visit(conn, active[0], "boundary")
        conn.execute("UPDATE group_visits SET routed=1 WHERE generation=?", (active[0],))
        conn.execute("""
            UPDATE presence_state SET state='rest', focus_chat_id=NULL, focus_topic_id=NULL,
                focus_user_name=NULL, note='', last_contact=NULL, generation=generation+1, updated_at=?
            WHERE id=1
        """, (datetime.now(local_zone()).isoformat(),))
    return True


def roster(conn, chat):
    people = [r[0] for r in conn.execute("""
        SELECT user_id FROM chat_members WHERE chat_id=? AND member_status='member'
        AND member_kind='user' ORDER BY user_id
    """, (chat,))]
    profile = conn.execute("SELECT member_count,roster_complete FROM group_profiles WHERE chat_id=?",
                           (chat,)).fetchone()
    return people, profile[0] if profile else 0, bool(profile and profile[1])


def changed(conn, row):
    people, total, _ = roster(conn, row["chat_id"])
    old, new = set(json.loads(row["roster"])), set(people)
    difference = len(old ^ new)
    return (difference >= 2 and difference / max(1, len(old | new)) >= .35 or
            bool(total and row["total"] and abs(total - row["total"]) >= max(2, row["total"] * .35)))


def effective(conn, policy, *, now=None):
    """Closeness influences tone, not permission to join an enabled ordinary group."""
    now = time.time() if now is None else now
    row = conn.execute("""
        SELECT a.*,p.group_class FROM group_assessment a JOIN group_profiles p USING(chat_id)
        WHERE a.chat_id=?
    """, (policy.key.chat_id,)).fetchone()
    if not policy.active or not policy.options.initiative:
        return "ordinary", False
    # A recorded restriction remains conservative even if the group assessment
    # becomes stale. Direct participant stop requests are enforced separately.
    norm = json.loads(row["norms"]).get(policy.key.topic_id, {}) if row else {}
    if norm.get("restrict"):
        return "ordinary", False
    close = (row and row["last_support"] and now-row["last_support"] < STALE
             and not changed(conn, row) and row["group_class"] == "close_circle")
    return ("close_circle" if close else "ordinary"), True


def window(conn, chat, fragments, *, now=None):
    """Summarize people-days over the window; present only bounded excerpts with local IDs."""
    now = time.time() if now is None else now
    people, total, complete = roster(conn, chat)
    familiar = {r[0] for r in conn.execute("""
        SELECT user_id FROM users WHERE relationship_type IN ('friend','partner','family','close_friend')
        OR (relationship_type='auto' AND sentiment>.2)
    """)}
    observed = conn.execute("""
        SELECT count(*),count(DISTINCT user_id),count(DISTINCT day) FROM group_observations
        WHERE chat_id=? AND last_seen BETWEEN ? AND ?
    """, (chat, now-WINDOW, now)).fetchone()
    participants, pairs, days, exchange_days = defaultdict(set), set(), set(), set()
    topics, policies, entries, examples = {}, {}, {}, {}
    labels = {}
    seen = set()
    for episode, summary in sorted(fragments, key=lambda pair: pair[0].rows[0].sent, reverse=True):
        if episode.id in seen or episode.key.chat_id != chat:
            continue
        seen.add(episode.id)
        topic = episode.key.topic_id
        valid = [r for r in episode.rows if now-WINDOW <= r.sent <= now and (r.eligible or r.own)]
        if not valid or not any(r.eligible for r in valid) or not summary.items:
            continue
        policy = policy_for(episode.key, conn=conn)
        if not policy or not policy.permits("night") or not analysis.valid(conn, policy, episode):
            continue
        policies[topic] = policy.version
        tag = topics.setdefault(topic, f"t{len(topics)+1}")
        authors = {r.mid: r.author for r in valid if r.eligible}
        sample = []
        for r in valid:
            day = _day(r.sent)
            if r.eligible:
                days.add(day)
                participants[r.author].add(day)
                if (parent := authors.get(r.parent)) and parent != r.author:
                    pairs.add(tuple(sorted((r.author, parent))))
            else:
                exchange_days.add(day)
            label = labels.setdefault(r.author, f"p{len(labels)+1}") if not r.own else "Мила"
            if len(sample) < 4:
                sample.append({"by": label, "text": shorten(r.text, 110)})
        ref = f"e{len(entries)+1}"
        entries[ref] = {"id": episode.id, "topic": topic, "refs": [list(r.ref) for r in episode.rows],
                        "last": max(r.sent for r in valid)}
        if len(examples) < 12:
            examples[ref] = {"topic": tag, "day": _day(valid[0].sent), "lines": sample,
                             "signals": sorted({i.kind for i in summary.items})}
    if not entries:
        return None
    size = sum(map(len, participants.values()))
    invitations, accepted = conn.execute("""
        SELECT count(*),coalesce(sum(EXISTS(
            SELECT 1 FROM group_log c WHERE c.trace=a.trace AND c.stage='choice'
            AND c.reason IN ('enter_dialog','send_message'))),0)
        FROM group_log a WHERE a.chat_id=? AND a.stage='community' AND a.reason='close_circle'
        AND a.created BETWEEN ? AND ?
    """, (chat, now-WINDOW, now)).fetchone()
    metrics = {"observed_person_days": observed[0], "observed_people": observed[1], "observed_days": observed[2],
               "read_person_days": size, "read_people": len(participants), "active_days": len(days),
               "familiar_share": round(sum(len(v) for uid, v in participants.items() if uid in familiar)/max(size, 1), 3),
               "returning_people": sum(len(v) > 1 for v in participants.values()), "pairs": len(pairs),
               "episodes": len(entries), "known": len(people), "total": total, "partial": not complete,
               "mila_days": len(exchange_days),
               "invitations": sum("invitation" in e["signals"] for e in examples.values()),
               "boundaries": sum("boundary" in e["signals"] for e in examples.values())}
    latest = conn.execute("SELECT version,snapshot FROM group_assessment WHERE chat_id=?", (chat,)).fetchone()
    fingerprint = hashlib.sha256(encoded([entries, people, total, policies]).encode()).hexdigest()
    if latest and latest["snapshot"] == fingerprint:
        return None
    # Keep these rates out of the model input to avoid self-reinforcing predictions.
    return {"chat": chat, "data": {"metrics": metrics, "episodes": examples}, "entries": entries,
            "monitoring": {"close_circle_notices": invitations, "accepted_notices": accepted},
            "topics": topics, "policies": policies, "roster": people, "snapshot": fingerprint,
            "version": latest[0] if latest else 0}


def valid(conn, group):
    chat = group["chat"]
    old = conn.execute("SELECT version FROM group_assessment WHERE chat_id=?", (chat,)).fetchone()
    if (old[0] if old else 0) != group["version"] or roster(conn, chat)[0] != group["roster"]:
        return False
    for topic, version in group["policies"].items():
        policy = policy_for(ConversationKey(chat, topic), conn=conn)
        if not policy or not policy.permits("night") or policy.version != version:
            return False
    for entry in group["entries"].values():
        key = ConversationKey(chat, entry["topic"])
        for ref in entry["refs"]:
            if not (row := audience.source(conn, key, *ref)) or conn.execute(
                    "SELECT 1 FROM users WHERE user_id=? AND relationship_type='blocked'",
                    (row["author_id"],)).fetchone():
                return False
    return True


def check(group, verdict):
    examples = group["data"]["episodes"]
    if (not set(verdict.evidence + verdict.contradictions) <= set(examples)
            or set(verdict.evidence) & set(verdict.contradictions)
            or any(norm.topic not in group["topics"].values() for norm in verdict.norms)):
        raise ValueError("invalid_reference")
    return verdict


async def assess(policy, group):
    verdict = await analysis.ask(policy, "community", group["data"], Verdict, night=True,
                                 check=lambda c: valid(c, group))
    return check(group, verdict)


def publish(conn, group, verdict, night, *, now=None):
    """Require two distinct nights and new support, symmetrically for demotion and promotion."""
    now = time.time() if now is None else now
    check(group, verdict)
    if not valid(conn, group):
        return False
    chat = group["chat"]
    old = conn.execute("SELECT * FROM group_assessment WHERE chat_id=?", (chat,)).fetchone()
    metrics = group["data"]["metrics"]
    examples = group["data"]["episodes"]
    support = [group["entries"][k] for k in set(verdict.evidence)]
    qualifying = (verdict.sufficient and verdict.group_class != "unknown" and len(support) >= 3
                  and len({examples[k]["day"] for k in verdict.evidence}) >= 2
                  and metrics["read_people"] >= 3 and metrics["pairs"] >= 2)
    outdated = old and (changed(conn, old) or old["last_support"] and now-old["last_support"] >= STALE)
    previous = old if old and not outdated else None
    support_ids = {item["id"] for item in support}
    seen = set(json.loads(previous["seen"])) if previous else set()
    fresh = bool(support_ids - seen)
    streak = 0
    last = previous["last_support"] if previous else None
    if qualifying:
        if previous and previous["proposal"] == verdict.group_class:
            streak = previous["streak"] + int(previous["night"] != night and fresh)
        else:
            streak = 1 if fresh else 0
        if fresh:
            last = max(entry["last"] for entry in support)
    if outdated or streak >= 2:
        conn.execute("UPDATE group_profiles SET group_class=? WHERE chat_id=?",
                     (verdict.group_class if streak >= 2 else "unknown", chat))
    topics = {v: k for k, v in group["topics"].items()}
    norms = {topics[n.topic]: {"description": n.description, "restrict": n.restrict} for n in verdict.norms}
    conn.execute("""
        INSERT OR REPLACE INTO group_assessment VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (chat, group["version"]+1, group["snapshot"], night, now, verdict.group_class,
          min(2, streak), encoded(sorted(entry["id"] for entry in group["entries"].values())),
          encoded(group["roster"]), metrics["total"], encoded({**metrics, **group["monitoring"]}), verdict.reason,
          encoded(sorted(support_ids)), encoded([group["entries"][k]["id"] for k in verdict.contradictions]),
          encoded(norms), last))
    return True
