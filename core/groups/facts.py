"""One attributed fact extraction per episode, with independent scoped evidence."""
from __future__ import annotations

import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from pydantic import Field

from core import db
from core.groups import analysis, audience
from core.local_time import local_zone


class Candidate(analysis.Strict):
    subject_ref: str
    author_ref: str
    claim: str = Field(min_length=1, max_length=260)
    evidence_refs: list[str] = Field(min_length=1, max_length=8)
    kind: Literal["fact", "confirmation", "correction"]
    previous_ref: str | None = None
    scope: Literal["author", "topic"]
    valid_until: str | None = None


class Extraction(analysis.Strict):
    items: list[Candidate] = Field(max_length=16)


def snapshot(conn, policy, episode):
    """Only show the verifier claims already visible in the episode's original topic."""
    result = {}
    target = audience.Audience(policy)
    for label, uid in episode.people.items():
        if not any(r.eligible and r.author == uid for r in episode.rows):
            continue
        for row in audience.visible(conn, target, "fact", uid, limit=4):
            old = conn.execute("SELECT revision,manually_edited,confidence_source FROM memories WHERE mem_id=?",
                               (row["id"],)).fetchone()
            if old and not old[1] and old[2] != "manual":
                result[f"f{len(result)+1}"] = {**row, "subject": label, "version": old[0]}
        if len(result) >= 16:
            break
    return result


def _expiry(value):
    if not value:
        return None
    end = date.fromisoformat(value) + timedelta(days=1)
    return datetime.combine(end, datetime.min.time(), local_zone()).timestamp()


def validate(episode, candidate, prior):
    """Fail closed on ambiguous speakers, insufficient ownership, or unsupported corrections."""
    who = episode.people.get(candidate.subject_ref)
    if not who or candidate.subject_ref != candidate.author_ref or not candidate.claim.strip():
        return False
    rows = [episode.sources.get(tag) for tag in candidate.evidence_refs]
    if not all(row and row.eligible and row.author == who and row in episode.rows for row in rows):
        return False
    words = " ".join(row.text for row in rows).casefold()
    if (re.search(r"(?i)(?:\bшутка\b|\bсарказм\b|/s\b|\bне рассказывай\b|\bпо секрету\b)", words)
            or analysis.negative(words) and not analysis.negative(candidate.claim)):
        return False
    if candidate.kind != "fact":
        ref = prior.get(candidate.previous_ref)
        if not ref or ref["subject"] != candidate.subject_ref:
            return False
        same = db._memory_key(ref["body"]) == db._memory_key(candidate.claim)
        if same != (candidate.kind == "confirmation"):
            return False
    elif candidate.previous_ref:
        return False
    try:
        until = _expiry(candidate.valid_until)
        return until is None or until > max(row.sent for row in rows)
    except (ValueError, OverflowError):
        return False


async def extract(policy, episode, prior):
    """Validate labels locally, then ask a second request to check all candidates against originals."""
    if not any(r.eligible for r in episode.rows):
        return []
    visible = {key: {"subject": item["subject"], "claim": item["body"]} for key, item in prior.items()}

    def current(conn):
        return (analysis.valid(conn, policy, episode) and
                all(conn.execute("SELECT 1 FROM memories WHERE mem_id=? AND revision=? AND content=?",
                                 (value["id"], value["version"], value["body"])).fetchone()
                    and audience.allowed(conn, audience.Audience(policy), "fact", value["id"])
                    for value in prior.values()))

    candidates = await analysis.ask(policy, "facts", {"episode": episode.packet(), "prior": visible},
                                    Extraction, night=True, check=current)
    valid = [item for item in candidates.items if validate(episode, item, prior)]
    checks = [{**item.model_dump(), "previous": visible.get(item.previous_ref)} for item in valid]
    approved = await analysis.verify(policy, episode, checks, night=True, category="fact", check=current)
    return [item for i, item in enumerate(valid) if i in approved]


def _match(conn, subject, text):
    conn.create_function("memory_key", 1, db._memory_key, deterministic=True)
    return conn.execute("""
        SELECT * FROM memories WHERE user_id=? AND memory_key(content)=? AND (type='fact' OR type IS NULL)
        AND fact_status='current' ORDER BY manually_edited DESC,private_origin DESC,rowid LIMIT 1
    """, (subject, db._memory_key(text))).fetchone()


def publish(conn, policy, episode, candidate, prior, *, now=None):
    """Revalidate a verified candidate inside the caller's short publication transaction."""
    now = time.time() if now is None else now
    if not validate(episode, candidate, prior) or not analysis.valid(conn, policy, episode):
        return None
    who = episode.people[candidate.subject_ref]
    if not audience.member(conn, policy.key.chat_id, who):
        return None
    until = _expiry(candidate.valid_until)
    if until and until <= now:
        return None
    sources = [episode.sources[label] for label in candidate.evidence_refs]
    # A retry of this episode may not replace a manually corrected source.
    if any(conn.execute("""
        SELECT 1 FROM memory_evidence e JOIN memories m ON e.item_id=m.mem_id
        WHERE e.chat_id=? AND e.topic_id=? AND e.message_id=? AND e.source_version=?
        AND e.item_kind='fact' AND e.revoked=0 AND m.user_id=? AND m.manually_edited=1
    """, (*policy.key.ids, *row.ref, who)).fetchone() for row in sources):
        return None
    claim = candidate.claim.strip()
    matched = _match(conn, who, claim)
    if matched and (matched["manually_edited"] or matched["confidence_source"] == "manual"):
        return None
    previous_id = None
    if candidate.previous_ref:
        expected = prior[candidate.previous_ref]
        old = conn.execute("SELECT * FROM memories WHERE mem_id=?", (expected["id"],)).fetchone()
        if (not old or old["user_id"] != who or old["revision"] != expected["version"] or
                old["manually_edited"] or old["confidence_source"] == "manual" or
                not audience.allowed(conn, audience.Audience(policy), "fact", old["mem_id"])):
            return None
        if candidate.kind == "correction":
            previous_id = old["mem_id"]
            last = conn.execute("""
                SELECT max(m.sent) FROM memory_evidence e JOIN group_message_meta m
                ON m.chat_id=e.chat_id AND m.message_id=e.message_id AND m.version=e.source_version
                WHERE e.item_kind='fact' AND e.item_id=? AND e.revoked=0
            """, (previous_id,)).fetchone()[0]
            if last is None or min(r.sent for r in sources) <= last:
                # A conflict with no established time order must not become a current claim.
                if not old["private_origin"]:
                    conn.execute("UPDATE memories SET fact_status='disputed' WHERE mem_id=?", (previous_id,))
                return None
            conn.execute("UPDATE memories SET fact_status='superseded' WHERE mem_id=?", (previous_id,))
    if matched:
        mem_id, version = matched["mem_id"], matched["revision"]
    else:
        mem_id, version = str(uuid.uuid4()), 1
        conn.execute("""
            INSERT INTO memories(mem_id,user_id,content,type,confidence_verified,confidence_source,
                                 private_origin,replaces_id,time)
            VALUES(?,?,?,'fact',1,'group',0,?,?)
        """, (mem_id, who, claim, previous_id, datetime.fromtimestamp(now, timezone.utc).isoformat()))
    audience.prove(conn, "fact", mem_id, version, policy.key, [r.ref for r in sources],
                   scope=candidate.scope, valid_until=until)
    return mem_id
