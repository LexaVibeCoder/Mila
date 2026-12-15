"""Explicit synthetic-only OpenRouter transport with a persistent spend ledger."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from decimal import Decimal, ROUND_CEILING
from pathlib import Path

import httpx

from .protocol import LIQUID, MAIN

# Cap input bytes and generated tokens too. At the selected rates even an uncached
# call is below $0.002. Hold $0.025 for a lost reply. Leave $1 outside the ledger.
CAP = 4_000_000_000
HOLD = 25_000_000
NANO = 1_000_000_000
URLS = {LIQUID: "https://openrouter.ai/api/alpha/decisions",
        MAIN: "https://openrouter.ai/api/v1/chat/completions"}


class Halt(Exception):
    """A safe message only. Never include a request, a credential or a response body."""


def cost_in_nanos(usage: dict) -> int | None:
    value = usage.get("cost")
    if type(value) not in (int, float) or not 0 <= value <= 100:
        return None
    return int((Decimal(str(value))*NANO).to_integral_value(rounding=ROUND_CEILING))


def token_count(usage, first, fallback):
    value = usage.get(first, usage.get(fallback))
    return value if type(value) is int and 0 <= value <= 10**8 else None


class Router:
    """Use one ledger for all steps. Failed or interrupted calls retain their hold."""

    def __init__(self, path: Path, *, transport=None):
        self.path = path
        self.transport = transport
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS ledger (
                    id INTEGER PRIMARY KEY, phase TEXT NOT NULL, model TEXT NOT NULL,
                    digest TEXT NOT NULL, reserved INTEGER NOT NULL, status TEXT NOT NULL,
                    input_tokens INTEGER, output_tokens INTEGER, latency_ms INTEGER
                )
            """)

    def reserve(self, phase, payload):
        model = payload.get("model")
        if phase not in ("blind", "static", "dynamic", "memory") or model not in URLS:
            raise Halt("unsupported phase or model")
        request = json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
        if len(request) > 48_000 or (model == MAIN and not 1 <= payload.get("max_tokens", 0) <= 2048):
            raise Halt("request exceeds evaluation bounds")
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            used = conn.execute("SELECT coalesce(sum(reserved),0) FROM ledger").fetchone()[0]
            if used + HOLD > CAP:
                raise Halt("evaluation spend cap")
            return conn.execute("INSERT INTO ledger(phase,model,digest,reserved,status) VALUES(?,?,?,?,'pending')",
                                (phase, model, hashlib.sha256(request).hexdigest(), HOLD)).lastrowid

    def settle(self, row, status, usage, elapsed):
        cost = cost_in_nanos(usage)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("""
                UPDATE ledger SET status=?, reserved=coalesce(?,reserved), input_tokens=?, output_tokens=?,
                latency_ms=? WHERE id=? AND status='pending'
            """, (status if cost is not None or status != "ok" else "cost_unknown", cost,
                  token_count(usage, "input_tokens", "prompt_tokens"),
                  token_count(usage, "output_tokens", "completion_tokens"), elapsed, row))
        if cost is not None and cost > HOLD:
            raise Halt("provider cost exceeded hold")
        if status == "ok" and cost is None:
            raise Halt("unknown provider cost")

    def usage(self):
        """Return aggregate charges, conservative holds and request counts only."""
        with closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute("""
                SELECT phase, model, status, count(*) AS calls, sum(input_tokens) AS inputs,
                       sum(output_tokens) AS outputs, sum(reserved) AS nanos
                FROM ledger GROUP BY phase, model, status ORDER BY phase, model, status
            """)]

    async def ask(self, phase: str, payload: dict):
        """No retries, provider fallback, redirects or user-controlled target."""
        key = os.getenv("OPENROUTER_API_KEY", "").strip()
        if not key:
            raise Halt("missing OPENROUTER_API_KEY")
        row = self.reserve(phase, payload)
        started = time.monotonic()
        usage, status = {}, "interrupted"
        try:
            async with httpx.AsyncClient(timeout=45, transport=self.transport, follow_redirects=False) as session:
                result = await session.post(URLS[payload["model"]], json=payload,
                                            headers={"Authorization": f"Bearer {key}"})
            if not result.is_success:
                status = f"http_{result.status_code}"
                raise Halt(status)
            data = result.json()
            if not isinstance(data, dict) or not isinstance(data.get("usage"), dict):
                status = "missing_usage"
                raise Halt(status)
            usage = data["usage"]
            status = "ok"
            return data
        except (httpx.HTTPError, ValueError) as exc:
            status = type(exc).__name__
            raise Halt(status) from None
        finally:
            self.settle(row, status, usage, round((time.monotonic()-started)*1000))
