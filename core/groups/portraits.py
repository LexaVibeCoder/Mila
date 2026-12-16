"""Small topic-scoped portrait items with exact fact and original dependencies."""
from __future__ import annotations

import time
import uuid
from contextlib import closing

from pydantic import Field

from core import db
from core.groups import analysis, audience, facts
from core.groups.tokens import encoded


class Point(analysis.Strict):
    subject: str
    text: str = Field(min_length=1, max_length=140)
    sources: list[str] = Field(min_length=1, max_length=4)
    valid_until: str | None = None


class Draft(analysis.Strict):
    items: list[Point] = Field(max_length=8)


def install(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_portrait_inputs (
            item_id TEXT NOT NULL REFERENCES group_items(id) ON DELETE CASCADE,
            mem_id TEXT NOT NULL, revision INTEGER NOT NULL,
            PRIMARY KEY(item_id,mem_id)
        );
        CREATE INDEX IF NOT EXISTS idx_portrait_memory ON group_portrait_inputs(mem_id,revision);
        CREATE TRIGGER IF NOT EXISTS version_manual_point AFTER UPDATE ON group_items
        WHEN NEW.kind='portrait' AND NEW.manual=1
        BEGIN UPDATE users SET card_version=card_version+1 WHERE user_id=NEW.subject; END;
    """)


def _manual(conn, policy, uid):
    return conn.execute("""
        SELECT 1 FROM group_items i JOIN memory_evidence e ON e.item_id=i.id
        WHERE i.kind='portrait' AND i.subject=? AND i.manual=1 AND i.status='current'
        AND e.chat_id=? AND e.topic_id=?
    """, (uid, *policy.key.ids)).fetchone()


def inputs(conn, policy, episode, summary, candidates):
    """No scan of the roster. A retry can use already published evidence from this episode."""
    items = {}
    for i, c in enumerate(candidates, 1):
        items[f"c{i}"] = {"subject": c.subject_ref, "claim": c.claim, "evidence": c.evidence_refs,
                          "valid_until": c.valid_until}
    for i, finding in enumerate(summary.items, 1):
        if finding.kind == "boundary" and all(episode.sources[k].eligible for k in finding.evidence):
            items[f"s{i}"] = {"subject": finding.by, "claim": finding.text, "evidence": finding.evidence,
                              "valid_until": finding.date}
    for key, fact in facts.snapshot(conn, policy, episode).items():
        evidence = {tuple(ref) for ref in conn.execute("""
            SELECT message_id,source_version FROM memory_evidence WHERE item_kind='fact' AND item_id=?
            AND item_version=? AND chat_id=? AND topic_id=? AND revoked=0 AND retained=0
        """, (fact["id"], fact["version"], *policy.key.ids))}
        labels = [tag for tag, row in episode.sources.items() if row in episode.rows and row.ref in evidence]
        if labels:
            items[key] = {"subject": fact["subject"], "claim": fact["body"], "evidence": labels,
                          "id": fact["id"], "version": fact["version"]}
    return {tag: item for tag, item in items.items()
            if not _manual(conn, policy, episode.people[item["subject"]])}


def _verify(point, items, episode):
    if not point.text.strip() or point.subject not in episode.people:
        return False
    for tag in point.sources:
        item = items.get(tag)
        if not item or item["subject"] != point.subject:
            return False
        for label in item["evidence"]:
            msg = episode.sources.get(label)
            if (not msg or msg not in episode.rows or not msg.eligible or
                    msg.author != episode.people[point.subject]):
                return False
        if analysis.negative(item["claim"]) and not analysis.negative(point.text):
            return False
    try:
        facts._expiry(point.valid_until)
    except (ValueError, OverflowError):
        return False
    return True


def _current(conn, policy, episode, items):
    if not analysis.valid(conn, policy, episode):
        return False
    for item in items.values():
        if _manual(conn, policy, episode.people[item["subject"]]):
            return False
        if "id" in item and (not audience.allowed(conn, audience.Audience(policy), "fact", item["id"])
                or not conn.execute("SELECT 1 FROM memories WHERE mem_id=? AND revision=?",
                                    (item["id"], item["version"])).fetchone()):
            return False
    return True


async def propose(policy, episode, summary, candidates):
    """One bounded batch, including this night's verified but uncommitted claims."""
    with closing(db.get_conn()) as conn:
        items = inputs(conn, policy, episode, summary, candidates)
    if not items:
        return {"items": [], "inputs": {}}
    visible = {tag: {k: v for k, v in item.items() if k not in ("id", "version")} for tag, item in items.items()}

    def current(conn):
        return _current(conn, policy, episode, items)

    result = await analysis.ask(policy, "portraits", {"claims": visible}, Draft, night=True, check=current)
    valid = [item for item in result.items if _verify(item, items, episode)]
    checks = [{**p.model_dump(), "basis": [visible[k] for k in p.sources]} for p in valid]
    approved = await analysis.verify(policy, episode, checks, night=True, category="portrait", check=current)
    chosen = [p for i, p in enumerate(valid) if i in approved]
    return {"items": [p.model_dump() for p in chosen],
            "inputs": {tag: items[tag] for p in chosen for tag in p.sources}}


def publish(conn, policy, episode, packet, fact_ids, permitted, *, now=None):
    """Keep unaffected/manual items; an obsolete input blocks just the dependent point."""
    now = time.time() if now is None else now
    complete = True
    inputs = packet["inputs"]
    for raw in packet["items"]:
        point = Point.model_validate(raw)
        if not _verify(point, inputs, episode):
            raise ValueError("invalid_portrait_reference")
        uid = episode.people[point.subject]
        used = {tag: inputs[tag] for tag in point.sources}
        if (uid not in permitted or not audience.member(conn, policy.key.chat_id, uid)
                or not _current(conn, policy, episode, used)):
            complete = False
            continue
        deps, refs = {}, set()
        until = [facts._expiry(point.valid_until), now + 90 * 86400]
        for tag, item in used.items():
            refs.update(episode.sources[k].ref for k in item["evidence"])
            until.append(facts._expiry(item.get("valid_until")))
            if tag.startswith("s"):
                continue
            mid = item.get("id") or fact_ids.get(tag)
            if not mid or not audience.allowed(conn, audience.Audience(policy), "fact", mid):
                break
            row = conn.execute("SELECT revision,content FROM memories WHERE mem_id=? AND user_id=?", (mid, uid)).fetchone()
            if not row or db._memory_key(row["content"]) != db._memory_key(item["claim"]):
                break
            deps[mid] = row["revision"]
        else:
            expiry = min(v for v in until if v is not None)
            if expiry <= now:
                continue
            identity = encoded([episode.id, uid, point.text, sorted(refs), sorted(deps.items())])
            pid = uuid.uuid5(uuid.NAMESPACE_OID, identity).hex
            conn.execute("""
                INSERT OR IGNORE INTO group_items(id,kind,subject,version,body,created,valid_until,status,episode_id)
                VALUES(?,'portrait',?,1,?,?,?,'current',?)
            """, (pid, uid, point.text, now, expiry, episode.id))
            audience.prove(conn, "portrait", pid, 1, policy.key, refs, scope="topic", valid_until=expiry)
            conn.executemany("INSERT OR IGNORE INTO group_portrait_inputs VALUES(?,?,?)",
                             ((pid, mid, rev) for mid, rev in deps.items()))
            continue
        complete = False
    return complete
