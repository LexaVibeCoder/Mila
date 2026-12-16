"""Rates, nearest-rank percentiles and missing usage on a deterministic stream."""
import time
from dataclasses import replace

from core.groups import audit, budget
from core.groups.policy import GroupOptions, Limits, configure_group, policy_for
from core.local_time import now_local


async def test_model_rates_latency_percentiles_and_partial_usage(api, invitation, database, originals):
    event = originals("70", "данные")
    for i in range(40):
        signal = replace(invitation, event=replace(invitation.event, seq=i))
        audit.record(signal, "event", "incoming")
        if i < 2:
            audit.record(signal, "liquid", "expired")
            audit.record(signal, "notification", "expired")  # one event can expire only once
    audit.record(replace(invitation, event=replace(invitation.event, seq=91)), "event", "own")
    with database:
        for i in range(1, 21):
            database.execute("""
                INSERT INTO group_calls(id,chat_id,topic_id,day,mode,provider,created,queue_ms,latency_ms,
                                        status,input_tokens,output_tokens,cost,model)
                VALUES(?,'-10','3',?,'active','liquid',?,?,?,'ok',10,3,?,'model-a')
            """, (str(i), now_local().date().isoformat(), time.time(), i, 2*i, .01 if i < 20 else None))
    data = (await api.get("-10/metrics?hours=1")).json()
    assert data["incoming"] == 40 and data["stale"] == 2 and data["stale_rate"] == .05
    row, = data["models"]
    assert row["per_100"] == 50 and row["calls"] == 20 and row["model"] == "model-a"
    assert row["queue_p50"] == 10 and row["queue_p95"] == 19
    assert row["model_p50"] == 20 and row["model_p95"] == 38
    assert (row["input_tokens"], row["output_tokens"], row["token_reports"]) == (200, 60, 20)
    assert row["priced"] == 19 and round(row["known_usd"], 2) == .19
    assert data["today"]["unknown"] == 1
    assert data["queue"]["notifications"] == 1
    assert data["backlog"]["messages"] == 1
    assert data["storage"]["archive"] == {"count": 1, "bytes": len(event.body.encode())}
    assert "данные" not in str(data)
    other = (await api.get("-10/metrics?mode=shadow")).json()
    assert other["stale_rate"] is None and not other["models"]
    assert other["today"] == data["today"]


async def test_unknown_price_and_daily_limit_have_separate_states(api, enabled, database):
    configure_group("-10", GroupOptions(mode="active", topics=["3"], providers=["liquid", "main"],
                                       limits=Limits(liquid=1, usd=1)))

    async def no_usage(_):
        return "reply"

    policy = policy_for(enabled.key)
    await budget.call(policy, "liquid", no_usage)
    data = (await api.get("-10/metrics")).json()
    row, = data["models"]
    assert row["known_usd"] is None and row["input_tokens"] is None and row["per_100"] is None
    assert row["model"] == policy.decision_model
    states = data["today"]["budgets"]
    assert states["liquid"] == {"limit": 1, "used": 1, "reason": "budget_exhausted"}
    assert states["main"]["reason"] == "price_unknown"
    assert (await api.get("-10/metrics?mode=off")).status_code == 422
    assert (await api.get("-50/metrics")).status_code == 404


async def test_pending_call_excluded_from_response_latency(api, enabled, database):
    with database:
        budget._reserve(database, enabled, "main", .123, time.time())
    row, = (await api.get("-10/metrics")).json()["models"]
    assert row["pending"] == 1 and row["model_p50"] is None and row["queue_p95"] == 123
