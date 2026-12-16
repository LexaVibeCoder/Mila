"""Stage relationship decisions during reflection and publish them at sleep commit."""

from contextlib import closing
from datetime import datetime, timedelta, timezone

import httpx

from core.db import get_bot_user_id, get_conn, record_attitude
from core.groups import budget, exchanges, reflection
from core.llm.alerts import report_llm_failure
from core.llm.decision import decide_choice, decision_model_config
from core.llm.persona import load_prompt
from core.local_time import now_local
from core.sleep.state import stage_operation

SIGNALS = {"closer": 0.1, "further": -0.1, "insufficient": 0.0}
DECAY_PERIOD = timedelta(days=30)
BATCH_SIZE = 48


async def _assess(client, messages, *, usage=None):
    return await decide_choice(
        client, decision_model_config(), {"dialogue": messages}, "relationship",
        load_prompt("relationship/assessment"),
        {"closer": "Сближение", "further": "Отдаление", "insufficient": "Недостаточно оснований"},
        usage=usage,
    )


def _last_manual_id(conn, peer):
    return conn.execute(
        "SELECT coalesce(max(id),0) FROM user_attitude_history WHERE user_id=? "
        "AND changed_by='manual'", (peer,),
    ).fetchone()[0]


def _utc(raw):
    value = datetime.fromisoformat(raw)
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _decay_anchor(conn, peer):
    # Both sides of a private chat count as contact, including media-only messages.
    row = conn.execute("""
        SELECT (SELECT max(time_start) FROM private_chunks WHERE chat_id=? AND type='raw'
                AND coalesce(kind,'text')!='silence' AND trim(content)!='') AS contact,
               (SELECT created_at FROM user_attitude_history WHERE user_id=?
                AND changed_by='manual' ORDER BY id DESC LIMIT 1) AS manual,
               (SELECT decay_through FROM relationship_progress WHERE user_id=?) AS accounted
    """, (peer, peer, peer)).fetchone()
    dates = []
    last = conn.execute("SELECT max(contact) FROM current_exchanges WHERE peer=?", (peer,)).fetchone()[0]
    if last:
        dates.append(datetime.fromtimestamp(last, timezone.utc))
    for raw in row:
        if raw:
            try:
                dates.append(_utc(raw))
            except (TypeError, ValueError):
                continue  # Some legacy timestamps are not parseable.
    return max(dates, default=None)


async def process_relationships(session_id: str) -> tuple[bool, str]:
    """Collect at most one new dialogue segment per peer and local night."""
    now = now_local()
    # A late-evening sleep and another after midnight belong to the same night.
    night = (now - timedelta(hours=12)).date().isoformat()
    own_id = get_bot_user_id()
    with closing(get_conn()) as conn:
        for row in conn.execute("SELECT user_id FROM users WHERE sentiment!=0 AND user_id!=? AND actor_kind='user' AND relationship_type!='blocked'",
                                (own_id or "",)).fetchall():
            peer = row["user_id"]
            anchor = _decay_anchor(conn, peer)
            if anchor and now - anchor >= DECAY_PERIOD:
                stage_operation(session_id, "decay", "relationships", peer, {"as_of": now.isoformat()})

        if not (own_id and decision_model_config()):
            return True, "Decision model or account identity unavailable"
        # Freeze the upper bound before waiting for any model requests.
        end = conn.execute("SELECT coalesce(max(id),0) FROM relationship_pending").fetchone()[0]
        upper = conn.execute("SELECT coalesce(max(read_seq),0) FROM group_message_meta").fetchone()[0]
        frozen = conn.execute("SELECT max_seq,night FROM group_night WHERE session=?", (session_id,)).fetchone()
        if frozen:
            upper = frozen["max_seq"]
            if conn.execute("SELECT 1 FROM group_night_topics WHERE session=?", (session_id,)).fetchone():
                night = frozen["night"]
        peers = conn.execute("""
            SELECT DISTINCT p.chat_id FROM (
                SELECT chat_id FROM relationship_pending WHERE id<=?
                UNION SELECT peer FROM current_exchanges WHERE assessed IS NULL AND in_seq<=? AND out_seq<=?
            ) p JOIN users u ON u.user_id=p.chat_id
            LEFT JOIN relationship_progress r ON r.user_id=p.chat_id
            WHERE p.chat_id!=? AND coalesce(r.assessed_day,'')!=?
            AND u.actor_kind='user' AND u.relationship_type!='blocked'
            ORDER BY p.chat_id
        """, (end, upper, upper, own_id, night)).fetchall()

    if not peers:
        return True, "No new dialogue segments"
    failures = 0
    async with httpx.AsyncClient(timeout=20) as client:
        for (peer,) in peers:
            with closing(get_conn()) as conn:
                rows = conn.execute("""
                    SELECT p.id, c.user_id, substr(c.content,1,1000) AS text
                    FROM relationship_pending p JOIN private_chunks c ON c.chunk_id=p.chunk_id
                    WHERE p.chat_id=? AND p.id<=? AND c.user_id IN (?,?)
                    ORDER BY p.id LIMIT ?
                """, (peer, end, peer, own_id, BATCH_SIZE)).fetchall()
                manual = _last_manual_id(conn, peer)
                def included(policy, row):
                    return reflection.include_pair(conn, session_id, policy, row)

                grouped, refs, policies = exchanges.collect(conn, peer, through=upper,
                                                            include=included if frozen else None)
            if not rows and not refs:
                continue
            messages = [{"speaker": "Мила" if r["user_id"] == own_id else "Собеседник",
                         "text": r["text"]} for r in rows]
            if grouped:
                messages = [{**m, "place": "private"} for m in messages] + grouped

            async def assess_groups(usage):
                with closing(get_conn()) as current:
                    if not exchanges.valid(current, peer, refs):
                        raise budget.CallDenied("cancelled")
                return await _assess(client, messages, usage=usage)

            try:
                if policies:
                    signal = await budget.call(policies[0], "night", assess_groups, interactive=False,
                                               additional=policies[1:], timeout=20,
                                               model=decision_model_config()["model"])
                else:
                    signal = await _assess(client, messages)
            except budget.CallDenied:
                failures += 1
                continue
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
                # A failed optional decision leaves the segment queued for the next sleep.
                if failures == 0:
                    await report_llm_failure("Ночная оценка отношений", exc)
                failures += 1
                continue
            stage_operation(session_id, "signal", "relationships", peer, {
                "signal": signal, "through": rows[-1]["id"] if rows else 0, "night": night,
                "manual": manual, "exchanges": refs,
            })
    return True, f"Relationship decisions deferred: {failures}"


def apply_relationship(conn, operation: str, peer: str, payload: dict) -> None:
    """Apply a staged change using the same transaction as the applied flag."""
    row = conn.execute("SELECT sentiment, relationship_type FROM users WHERE user_id=?",
                       (peer,)).fetchone()
    if not row or row["relationship_type"] == "blocked":
        return
    old = float(row["sentiment"] or 0)
    if operation == "signal":
        refs = payload.get("exchanges", [])
        if (not exchanges.valid(conn, peer, refs) or conn.execute(
                "SELECT 1 FROM relationship_progress WHERE user_id=? AND assessed_day=?",
                (peer, payload["night"])).fetchone()):
            return
        consumed = conn.execute("DELETE FROM relationship_pending WHERE chat_id=? AND id<=?",
                                (peer, payload["through"])).rowcount
        if not consumed and not refs:
            return
        exchanges.consume(conn, refs, payload["night"])
        conn.execute("""
            INSERT INTO relationship_progress(user_id, assessed_day) VALUES (?,?)
            ON CONFLICT(user_id) DO UPDATE SET assessed_day=excluded.assessed_day
        """, (peer, payload["night"]))
        if _last_manual_id(conn, peer) != payload["manual"]:
            return
        new = max(-1, min(1, round(old + SIGNALS[payload["signal"]], 10)))
        source = "sleep"
    elif operation == "decay":
        # Re-read contact and manual edits at commit; either can occur while asleep.
        anchor = _decay_anchor(conn, peer)
        if not anchor:
            return
        periods = (_utc(payload["as_of"]) - anchor) // DECAY_PERIOD
        if periods < 1:
            return
        magnitude = max(0, round(abs(old) - 0.05 * periods, 10))
        new = magnitude if old >= 0 else -magnitude
        conn.execute("""
            INSERT INTO relationship_progress(user_id, decay_through) VALUES (?,?)
            ON CONFLICT(user_id) DO UPDATE SET decay_through=excluded.decay_through
        """, (peer, (anchor + periods * DECAY_PERIOD).isoformat()))
        source = "decay"
    else:
        raise ValueError("Unknown staged relationship operation")
    if new != old:
        conn.execute("UPDATE users SET sentiment=? WHERE user_id=?", (new, peer))
        record_attitude(conn, peer, new, row["relationship_type"] or "auto", source)
