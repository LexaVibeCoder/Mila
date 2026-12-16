"""Content-free group load measurements. Only provider-reported prices are summed."""
from __future__ import annotations

import time
from typing import get_args

from core.groups import budget
from core.groups.policy import Provider
from core.local_time import now_local


def _calls(conn, chat, since, incoming, mode):
    # Nearest rank, excluding unfinished calls from latency but retaining their queue times.
    rows = conn.execute("""
        WITH ranked AS (
            SELECT *,row_number() OVER (PARTITION BY provider,model ORDER BY queue_ms) AS q,
                row_number() OVER (PARTITION BY provider,model ORDER BY latency_ms IS NULL,latency_ms) AS t,
                count(*) OVER (PARTITION BY provider,model) AS n,
                count(latency_ms) OVER (PARTITION BY provider,model) AS timed
            FROM group_calls WHERE chat_id=? AND created>=? AND (? IS NULL OR mode=?)
        )
        SELECT provider,model,count(*) AS calls,sum(input_tokens) AS input_tokens,
            sum(output_tokens) AS output_tokens,sum(cost) AS known_usd,count(cost) AS priced,
            sum(input_tokens IS NOT NULL AND output_tokens IS NOT NULL) AS token_reports,
            sum(status='pending') AS pending,sum(status NOT IN ('ok','pending')) AS failed,
            max(CASE WHEN q=(n+1)/2 THEN queue_ms END) AS queue_p50,
            max(CASE WHEN q=(n*95+99)/100 THEN queue_ms END) AS queue_p95,
            max(CASE WHEN t=(timed+1)/2 THEN latency_ms END) AS model_p50,
            max(CASE WHEN t=(timed*95+99)/100 THEN latency_ms END) AS model_p95
        FROM ranked GROUP BY provider,model ORDER BY provider,model
    """, (chat, since, mode, mode))
    for row in rows:
        yield {**dict(row), "per_100": 100 * row["calls"] / incoming if incoming else None}


def _storage(conn, chat):
    """Measure logical payload bytes, not a share of SQLite pages or the host's filesystem."""
    totals = {}
    for name, sql in (
        ("inbox", "SELECT count(*),sum(length(CAST(payload AS BLOB))+coalesce(length(CAST(body AS BLOB)),0)) "
                  "FROM group_inbox WHERE chat_id=?"),
        ("archive", "SELECT count(*),sum(length(CAST(c.content AS BLOB))) "
                    "FROM group_message_meta m JOIN chunks c USING(chunk_id) WHERE m.chat_id=?"),
        ("vectors", "SELECT count(*),sum(length(embedding)) FROM group_vectors WHERE chat_id=?"),
        ("items", "SELECT count(*),sum(length(CAST(body AS BLOB))) FROM group_items WHERE id IN "
                  "(SELECT item_id FROM memory_evidence WHERE chat_id=? AND revoked=0 AND item_kind!='fact')"),
        ("facts", "SELECT count(*),sum(length(CAST(content AS BLOB))) FROM memories WHERE mem_id IN "
                  "(SELECT item_id FROM memory_evidence WHERE chat_id=? AND revoked=0 AND item_kind='fact')"),
    ):
        count, size = conn.execute(sql, (chat,)).fetchone()
        totals[name] = {"count": count, "bytes": size or 0}
    return totals


def _backlog(conn, chat):
    messages = conn.execute("""
        SELECT count(*) FROM group_message_meta m WHERE chat_id=? AND NOT service AND NOT redacted
        AND NOT EXISTS (SELECT 1 FROM group_receipts r WHERE r.chat_id=m.chat_id
            AND r.message_id=m.message_id AND (r.deleted OR r.version>m.version))
        AND NOT EXISTS (SELECT 1 FROM users WHERE user_id=m.author_id AND relationship_type='blocked')
        AND NOT EXISTS (SELECT 1 FROM group_episode_sources s WHERE s.chat_id=m.chat_id
            AND s.message_id=m.message_id AND s.version=m.version AND s.covered=1)
    """, (chat,)).fetchone()[0]
    stages = dict(conn.execute("""
        WITH tasks(task) AS (VALUES('facts'),('plans'),('portraits'))
        SELECT t.task,count(*) FROM group_episodes e CROSS JOIN tasks t
        WHERE e.chat_id=? AND e.status='published' AND NOT EXISTS (
            SELECT 1 FROM group_progress p WHERE p.chat_id=e.chat_id AND p.topic_id=e.topic_id
            AND p.task=t.task AND p.item_id=e.id AND p.version=e.version)
        GROUP BY t.task
    """, (chat,)))
    return {
        "messages": messages, **{task: stages.get(task, 0) for task in ("facts", "plans", "portraits")},
        "exchanges": conn.execute("SELECT count(*) FROM current_exchanges WHERE chat_id=? AND assessed IS NULL",
                                  (chat,)).fetchone()[0],
        "index": conn.execute("SELECT count(*) FROM group_index_jobs WHERE chat_id=?", (chat,)).fetchone()[0],
    }


def report(conn, chat, options, hours, *, mode=None, now=None):
    """Compare mode-specific rates over one interval with live, shared daily limits."""
    now = time.time() if now is None else now
    day = now_local().date().isoformat()
    since = now - min(hours, options.diagnostic_days * 24) * 3600
    incoming, stale = conn.execute("""
        WITH events AS (
            SELECT trace, max(stage='event' AND reason='incoming') AS incoming,
                max(reason IN ('expired','superseded','focus_changed','rebuild')) AS stale
            FROM group_log WHERE chat_id=? AND created>=? AND (? IS NULL OR mode=?) GROUP BY trace
        )
        SELECT count(*),coalesce(sum(stale),0) FROM events WHERE incoming=1
    """, (chat, since, mode, mode)).fetchone()
    calls = list(_calls(conn, chat, since, incoming, mode))
    known, unknown = conn.execute("""
        SELECT sum(cost),count(*)-count(cost) FROM group_calls WHERE chat_id=? AND day=?
    """, (chat, day)).fetchone()
    return {
        "since": since, "until": now, "incoming": incoming, "stale": stale,
        "stale_rate": stale/incoming if incoming else None, "models": calls,
        "today": {"day": day, "known_usd": known, "unknown": unknown, "limit_usd": options.limits.usd,
                  "budgets": {key: budget.availability(conn, chat, options.limits, key, day, now)
                              for key in get_args(Provider)}},
        "storage": _storage(conn, chat), "backlog": _backlog(conn, chat),
        "uncertain": conn.execute("SELECT count(*) FROM group_sends WHERE chat_id=? "
                                  "AND status IN ('pending','unknown')", (chat,)).fetchone()[0],
    }
