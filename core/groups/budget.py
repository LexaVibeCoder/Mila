"""Transactional per-group request budgets and content-free provider accounting."""

from __future__ import annotations

import asyncio
import math
import time
import uuid
from contextlib import closing
from email.utils import parsedate_to_datetime

import httpx

from config import settings
from core import db
from core.groups.attention import awake
from core.groups.policy import Policy, Provider
from core.groups.schema import add_columns
from core.llm.chatgpt_auth import ChatGPTError
from core.local_time import now_local


class CallDenied(Exception):
    """Stable reason code without a request, provider body or exception message."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def install(conn):
    """Request IDs survive a crash between reservation and provider response."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS group_calls (
            id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, topic_id TEXT NOT NULL,
            day TEXT NOT NULL, mode TEXT NOT NULL, provider TEXT NOT NULL,
            created REAL NOT NULL, queue_ms INTEGER NOT NULL, latency_ms INTEGER,
            status TEXT NOT NULL, input_tokens INTEGER, output_tokens INTEGER, cost REAL
        );
        CREATE INDEX IF NOT EXISTS idx_calls_day ON group_calls(chat_id, day, provider);
        CREATE INDEX IF NOT EXISTS idx_calls_created ON group_calls(chat_id, created);
        CREATE TABLE IF NOT EXISTS group_provider_pause (
            provider TEXT PRIMARY KEY, until REAL NOT NULL
        );
    """)

    add_columns(conn, "group_calls", model="TEXT")


def availability(conn, chat, limits, provider, day, now):
    """Share the admission rule between the operator view and the actual reservation."""
    used = conn.execute("SELECT count(*) FROM group_calls WHERE chat_id=? AND day=? AND provider=?",
                        (chat, day, provider)).fetchone()[0]
    limit = getattr(limits, provider)
    state = {"used": used, "limit": limit, "reason": None}
    if conn.execute("SELECT 1 FROM group_provider_pause WHERE provider=? AND until>?",
                    (provider, now)).fetchone():
        state["reason"] = "provider_pause"
    elif limit is not None and used >= limit:
        state["reason"] = "budget_exhausted"
    elif limits.usd is not None:
        spent, unknown, pending = conn.execute("""
            SELECT coalesce(sum(cost),0), count(*)-count(cost), sum(status='pending')
            FROM group_calls WHERE chat_id=? AND day=?
        """, (chat, day)).fetchone()
        if spent >= limits.usd:
            state["reason"] = "budget_exhausted"
        elif pending or unknown:
            state["reason"] = "budget_pending" if pending else "price_unknown"
    return state


def _model(policy, provider):
    from Mila_observatory.runtime import runtime_config
    if provider in ("night", "main"):
        section = "night_llm" if provider == "night" else "llm"
        return runtime_config.get(f"{section}.model") or settings.MAIN_LLM_MODEL
    return {"liquid": policy.decision_model, "embeddings": settings.EMBED_MODEL,
            "reranker": "BGE"}.get(provider)


def _reserve(conn, policy: Policy, provider: Provider, queued: float, now: float, model=None) -> str:
    if not policy.permits(provider) or not policy.current(conn=conn):
        raise CallDenied("access_denied")
    chat = policy.key.chat_id
    day = now_local().date().isoformat()
    status = availability(conn, chat, policy.options.limits, provider, day, now)
    if status["reason"]:
        raise CallDenied(status["reason"])
    call_id = uuid.uuid4().hex
    conn.execute("""
        INSERT INTO group_calls(id, chat_id, topic_id, day, mode, provider, created, queue_ms, status, model)
        VALUES(?,?,?,?,?,?,?,?,'pending',?)
    """, (call_id, *policy.key.ids, day, policy.mode, provider, now, max(0, round(queued * 1000)),
          model or _model(policy, provider)))
    return call_id


def _retry_after(raw):
    try:
        delay = float(raw)
    except (ValueError, TypeError):
        try:
            delay = parsedate_to_datetime(raw).timestamp() - time.time()
        except (ValueError, TypeError, OverflowError):
            return 60
    return max(1, delay) if math.isfinite(delay) else 60


def _number(value):
    return value if type(value) in (float, int) and 0 <= value < 2**53 else None


def _finish(call_id, provider, started, status, usage, pause):
    latency = max(0, round(1000 * (time.monotonic() - started)))
    with closing(db.get_conn()) as conn, conn:
        conn.execute("""
            UPDATE group_calls SET latency_ms=?, status=?, input_tokens=?, output_tokens=?, cost=?
            WHERE id=?
        """, (latency, status, _number(usage.get("input_tokens", usage.get("prompt_tokens"))),
              _number(usage.get("output_tokens", usage.get("completion_tokens"))),
              _number(usage.get("cost")), call_id))
        if pause:
            conn.execute("""
                INSERT INTO group_provider_pause VALUES (?,?)
                ON CONFLICT(provider) DO UPDATE SET until=max(until,excluded.until)
            """, (provider, time.time() + pause))


async def call(policy: Policy, provider: Provider, request, *, queued: float = 0,
               timeout: float = 30, interactive: bool = True, additional=(), model: str | None = None):
    """Reserve once before the request. No retries, fallback, or DB lock during I/O."""
    if interactive and not awake():
        raise CallDenied("sleep")
    # A shared relationship decision reserves one slot per group in the same transaction.
    policies = (policy, *additional)
    unique = {p.key.chat_id: p for p in policies}
    with closing(db.get_conn()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not all(p.permits(provider) and p.current(conn=conn) for p in policies):
            raise CallDenied("access_denied")
        call_ids = [_reserve(conn, p, provider, queued, time.time(), model) for p in unique.values()]
    status, pause, usage = "error", 0, {}
    started = time.monotonic()
    try:
        async with asyncio.timeout(timeout):
            result = await request(usage.update)
        if not all(p.current() for p in policies) or interactive and not awake():
            raise CallDenied("cancelled")
        status = "ok"
        return result
    except CallDenied as exc:
        status = exc.code
        raise
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    except (TimeoutError, httpx.TimeoutException):
        status = "timeout"
    except ChatGPTError as exc:
        # The plan transport already enforces its account-wide cooldown. Keep
        # the same group-level budget and content-free outcomes as the API.
        if exc.status == 429:
            status = "rate_limited"
            pause = _retry_after(exc.retry_after or 60)
        elif exc.status in (401, 403):
            status = "access_denied"
        else:
            status = "provider_error"
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 429:
            status = "rate_limited"
            pause = _retry_after(exc.response.headers.get("retry-after"))
        else:
            status = "http_error"
    except (KeyError, ValueError, TypeError, AttributeError):
        status = "invalid_response"
    except PermissionError:
        status = "access_denied"
    except Exception:
        status = "provider_error"
    finally:
        for i, call_id in enumerate(call_ids):
            share = usage.copy()
            if len(call_ids) > 1:
                for key in ("input_tokens", "output_tokens", "prompt_tokens", "completion_tokens", "cost"):
                    value = _number(usage.get(key))
                    if value is not None:
                        share[key] = (value / len(call_ids) if key == "cost" else
                                      (int(value) + i) // len(call_ids))
            _finish(call_id, provider, started, status, share, pause)
    raise CallDenied(status)


async def evaluate(signal, state, *, client=None) -> str:
    """Return one valid Liquid choice or an explicit degradation code."""
    from core.groups import liquid

    if not signal.policy.permits("liquid"):
        return "access_denied"
    if not settings.DECISION_API_KEY.strip():
        return "missing_key"

    async def request(usage):
        if client is not None:
            return await liquid.decide(client, signal, state, usage=usage)
        async with httpx.AsyncClient(timeout=8) as session:
            return await liquid.decide(session, signal, state, usage=usage)

    try:
        return await call(signal.policy, "liquid", request,
                          queued=time.time() - signal.event.received, timeout=8)
    except CallDenied as exc:
        return exc.code
