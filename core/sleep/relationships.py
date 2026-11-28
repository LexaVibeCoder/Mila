"""Stage relationship decisions during reflection and publish them at sleep commit."""

from contextlib import closing
from datetime import datetime, timedelta, timezone

import httpx

from config import settings
from core.db import get_bot_user_id, get_conn, record_attitude
from core.llm.alerts import report_llm_failure
from core.llm.persona import load_prompt
from core.local_time import now_local
from core.sleep.state import stage_operation
from Mila_observatory.runtime import runtime_config

SIGNALS = {"closer": 0.1, "further": -0.1, "insufficient": 0.0}
DECAY_PERIOD = timedelta(days=30)
BATCH_SIZE = 48


async def _assess(client, messages):
    config = runtime_config.get_model_section("decision_llm")
    base = config["api_base"].strip().rstrip("/")
    if not base or base == "https://openrouter.ai/api/v1":
        base = "https://openrouter.ai/api/alpha"
    response = await client.post(
        f"{base}/decisions",
        headers={"Authorization": f"Bearer {settings.DECISION_API_KEY.strip()}"},
        json={
            "model": config["model"].strip(), "state": {"dialogue": messages},
            "questions": {"relationship": {
                "type": "choice", "instructions": load_prompt("relationship/assessment"),
                "criteria": {"closer": "Сближение", "further": "Отдаление",
                             "insufficient": "Недостаточно оснований"},
            }},
        },
    )
    response.raise_for_status()
    answer = response.json()["answers"]["relationship"]
    if answer.get("type") != "choice" or answer.get("choice") not in SIGNALS:
        raise ValueError("Invalid relationship decision")
    return answer["choice"]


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
        SELECT (SELECT max(time_start) FROM chunks WHERE chat_id=? AND type='raw'
                AND coalesce(kind,'text')!='silence' AND trim(content)!='') AS contact,
               (SELECT created_at FROM user_attitude_history WHERE user_id=?
                AND changed_by='manual' ORDER BY id DESC LIMIT 1) AS manual,
               (SELECT decay_through FROM relationship_progress WHERE user_id=?) AS accounted
    """, (peer, peer, peer)).fetchone()
    dates = []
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
        for row in conn.execute("SELECT user_id FROM users WHERE sentiment!=0 AND user_id!=?",
                                (own_id or "",)).fetchall():
            peer = row["user_id"]
            anchor = _decay_anchor(conn, peer)
            if anchor and now - anchor >= DECAY_PERIOD:
                stage_operation(session_id, "decay", "relationships", peer, {"as_of": now.isoformat()})

        if not (own_id and runtime_config.get_model_section("decision_llm")["model"].strip()
                and settings.DECISION_API_KEY.strip()):
            return True, "Decision model or account identity unavailable"
        # Freeze the upper bound before waiting for any model requests.
        end = conn.execute("SELECT coalesce(max(id),0) FROM relationship_pending").fetchone()[0]
        peers = conn.execute("""
            SELECT DISTINCT p.chat_id FROM relationship_pending p
            JOIN users u ON u.user_id=p.chat_id
            LEFT JOIN relationship_progress r ON r.user_id=p.chat_id
            WHERE p.id<=? AND p.chat_id!=? AND coalesce(r.assessed_day,'')!=?
            ORDER BY p.chat_id
        """, (end, own_id, night)).fetchall()

    if not peers:
        return True, "No new dialogue segments"
    failures = 0
    async with httpx.AsyncClient(timeout=20) as client:
        for (peer,) in peers:
            with closing(get_conn()) as conn:
                rows = conn.execute("""
                    SELECT p.id, c.user_id, substr(c.content,1,1000) AS text
                    FROM relationship_pending p JOIN chunks c ON c.chunk_id=p.chunk_id
                    WHERE p.chat_id=? AND p.id<=? AND c.user_id IN (?,?)
                    ORDER BY p.id LIMIT ?
                """, (peer, end, peer, own_id, BATCH_SIZE)).fetchall()
                manual = _last_manual_id(conn, peer)
            if not rows:
                continue
            messages = [{"speaker": "Мила" if r["user_id"] == own_id else "Собеседник",
                         "text": r["text"]} for r in rows]
            try:
                signal = await _assess(client, messages)
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
                # A failed optional decision leaves the segment queued for the next sleep.
                if failures == 0:
                    await report_llm_failure("Ночная оценка отношений", exc)
                failures += 1
                continue
            stage_operation(session_id, "signal", "relationships", peer, {
                "signal": signal, "through": rows[-1]["id"], "night": night, "manual": manual,
            })
    return True, f"Relationship decisions deferred: {failures}"


def apply_relationship(conn, operation: str, peer: str, payload: dict) -> None:
    """Apply a staged change using the same transaction as the applied flag."""
    row = conn.execute("SELECT sentiment, relationship_type FROM users WHERE user_id=?",
                       (peer,)).fetchone()
    if not row:
        return
    old = float(row["sentiment"] or 0)
    if operation == "signal":
        consumed = conn.execute("DELETE FROM relationship_pending WHERE chat_id=? AND id<=?",
                                (peer, payload["through"])).rowcount
        if not consumed:
            return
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
