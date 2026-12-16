"""Provider calls use a checked reservation and never turn errors into ignore."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from config import settings
from core.groups import budget
from core.groups.policy import GroupOptions, Limits, configure_group, policy_for


@pytest.fixture
def signal(enabled):
    return SimpleNamespace(policy=enabled, event=SimpleNamespace(received=time.time() - 0.1))


async def test_key_and_rate_limit(signal, database, monkeypatch):
    client = AsyncMock()
    assert await budget.evaluate(signal, {}, client=client) == "missing_key"
    client.post.assert_not_awaited()
    monkeypatch.setattr(settings, "DECISION_API_KEY", "synthetic")
    client.post.return_value = httpx.Response(429, request=httpx.Request("POST", "https://example.invalid"),
                                              headers={"Retry-After": "75"})
    assert await budget.evaluate(signal, {}, client=client) == "rate_limited"
    assert await budget.evaluate(signal, {}, client=client) == "provider_pause"
    client.post.assert_awaited_once()
    assert database.execute("SELECT until FROM group_provider_pause").fetchone()[0] > time.time() + 70


@pytest.mark.parametrize(("response", "outcome"), [
    ({"answers": {}}, "invalid_response"),
    ({"answers": {"action": {"choice": "ignore", "type": "choice"}}}, "ignore"),
    (httpx.ReadTimeout("timeout"), "timeout"),
])
async def test_error_categories_and_unknown_price(signal, monkeypatch, database, response, outcome):
    monkeypatch.setattr(settings, "DECISION_API_KEY", "synthetic")
    configure_group("-10", GroupOptions(mode="active", topics=["3"], providers=["liquid"], limits=Limits(usd=1)))
    signal.policy = policy_for(signal.policy.key)

    def serve(request):
        if isinstance(response, Exception):
            raise response
        return httpx.Response(200, json=response)

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        assert await budget.evaluate(signal, {}, client=client) == outcome
        assert await budget.evaluate(signal, {}, client=client) == "price_unknown"
    row = database.execute("SELECT * FROM group_calls").fetchone()
    assert row["cost"] is None and row["queue_ms"] >= 90


async def test_budget_is_reserved_across_topics_and_used_only_once(enabled, database):
    configure_group("-10", GroupOptions(mode="active", topics=["3", "4"],
                    providers=["liquid"], limits=Limits(liquid=1)))
    policy = policy_for(enabled.key)
    gate = asyncio.Event()

    async def run(usage):
        await gate.wait()
        usage({"input_tokens": 43, "output_tokens": 2, "cost": 0.002})
        return "reply"

    task = asyncio.create_task(budget.call(policy, "liquid", run))
    await asyncio.sleep(0)
    with pytest.raises(budget.CallDenied, match="budget_exhausted"):
        await budget.call(policy_for(type(enabled.key)("-10", "4")), "liquid", run)
    gate.set()
    assert await task == "reply"
    assert tuple(database.execute("SELECT status, input_tokens, output_tokens, cost FROM group_calls").fetchone()) == (
        "ok", 43, 2, 0.002)
