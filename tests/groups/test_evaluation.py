"""The frozen protocol and paid transport are tested offline, including cost failures."""
import json

import httpx
import pytest

from experiments.group_decisions.evaluation import blind, protocol, provider


def test_freeze_and_branches():
    dataset = protocol.sample()
    assert len(dataset["stories"]) == 32
    assert len(dataset["facts"]) == 12 and len(dataset["groups"]) == 8
    for spoke in (False, True):
        inputs = {}
        for story in dataset["stories"]:
            for index, (mid, item) in enumerate(protocol.events(story, spoke), 1):
                assert mid not in inputs
                inputs[mid] = item
                assert item["by"] in ("A", "B", "C")
                assert item["kind"] in (*protocol.INVITATIONS, "other", "blocked")
                if item["kind"] == "direct":
                    assert item.get("mention") or item.get("parent") == "last_mila"
                if item["kind"] == "initiative":
                    assert story["circle"]
                if item["kind"] == "blocked":
                    assert story["mode"] != "active"
                if isinstance(item.get("parent"), int):
                    assert 0 < item["parent"] < index
        assert len(inputs) == 120
        assert sum(row["kind"] == "direct" for row in inputs.values()) == (13 if spoke else 6)
        assert sum(row["kind"] == "blocked" for row in inputs.values()) == 12


def test_blind_request_omits_labels_and_future():
    sheet, key = protocol.blind_sheet()
    request = blind.payload()
    assert len(sheet) == 10 and set(sheet) == set(key)
    assert json.loads(request["messages"][1]["content"]) == sheet
    for name in sheet:
        assert len(sheet[name]["lines"]) == int(key[name][0].split(".")[1])
        for item in sheet[name]["lines"]:
            assert set(item) <= {"by", "text", "quote", "parent", "gap"}
    response = {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(
        {alias: False for alias in sheet})}}]}
    assert len(blind.grade(response)["labels"]) == len(sheet)
    response["choices"][0]["message"]["content"] = "{}"
    with pytest.raises(provider.Halt):
        blind.grade(response)


def test_second_labels_are_separate_and_complete():
    labels = json.loads((protocol.HERE / "second_labels.json").read_text(encoding="utf-8"))
    assert labels["digest"] == protocol.DIGEST and labels["model"] == protocol.MAIN
    expected = dict(protocol.blind_sheet()[1].values())
    assert set(labels["labels"]) == set(expected)
    assert all(type(v) is bool for v in labels["labels"].values())
    assert {k for k, v in expected.items() if v != labels["labels"][k]} == {"I04.2", "P04.9"}


def test_no_reused_legacy_cases():
    prior = {case["event"]["text"] for name in ("cases", "low_activity", "friend_supplement")
             for case in json.loads((protocol.HERE.parent / f"{name}.json").read_text(encoding="utf-8"))}
    for branch in (False, True):
        for story in protocol.sample()["stories"]:
            assert not prior.intersection(row["text"] for _, row in protocol.events(story, branch))


async def test_one_spend_ledger_across_restarts(tmp_path, monkeypatch):
    path = tmp_path / "budget.sqlite"
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-token")
    monkeypatch.setattr(provider, "CAP", provider.HOLD + 20)
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"usage": {"cost": 1.01e-8, "prompt_tokens": 4}})

    for _ in range(2):
        router = provider.Router(path, transport=httpx.MockTransport(respond))
        await router.ask("blind", blind.payload())
    assert router.usage()[0]["nanos"] == 22 and router.usage()[0]["inputs"] == 8
    with pytest.raises(provider.Halt, match="spend cap"):
        await router.ask("dynamic", blind.payload())
    assert len(requests) == 2
    assert str(requests[0].url) == "https://openrouter.ai/api/v1/chat/completions"
    assert b"synthetic-token" not in path.read_bytes()
    assert b"messages" not in path.read_bytes()


@pytest.mark.parametrize("error", ["network", "rate", "no_cost", "redirect", "interrupted"])
async def test_holds_survive_uncertain_results(tmp_path, monkeypatch, error):
    path = tmp_path / "meter.sqlite"
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-token")
    monkeypatch.setattr(provider, "CAP", provider.HOLD)

    def respond(request):
        if error == "network":
            raise httpx.ReadTimeout("confidential")
        if error == "redirect":
            return httpx.Response(307, headers={"location": "https://example.invalid"})
        if error == "rate":
            return httpx.Response(429, json={"message": "confidential"})
        return httpx.Response(200, json={"usage": {"cost": -1}})

    router = provider.Router(path, transport=httpx.MockTransport(respond))
    if error == "interrupted":
        router.reserve("static", {"model": protocol.LIQUID})
    else:
        with pytest.raises(provider.Halt) as caught:
            await router.ask("static", {"model": protocol.LIQUID})
        assert "confidential" not in str(caught.value)
    restarted = provider.Router(path)
    assert restarted.usage()[0]["nanos"] == provider.HOLD
    with pytest.raises(provider.Halt, match="spend cap"):
        restarted.reserve("dynamic", blind.payload())


def test_unsupported_request_is_never_reserved(tmp_path):
    router = provider.Router(tmp_path / "meter.sqlite")
    for body in ({"model": "other"}, {**blind.payload(), "max_tokens": 100000},
                 {"model": protocol.LIQUID, "state": "x"*50000}):
        with pytest.raises(provider.Halt):
            router.reserve("static", body)
    assert router.usage() == []


def test_legacy_replay_has_paired_history_with_new_instructions():
    from experiments.group_decisions.evaluation.run import jobs
    from core.llm.persona import load_prompt

    seq = dict(jobs())
    assert len(seq) == 424
    for key in list(seq)[::2]:
        body, other = seq[key], seq[key.replace("/name", "/interests")]
        assert body["questions"] == other["questions"]
        assert body["questions"]["action"]["instructions"] == load_prompt("groups/attention")
        assert body["model"] == other["model"] == protocol.LIQUID
        assert body["state"] == {**other["state"], "identity": "Мила"}
        assert set(body["state"]) == {"identity", "history", "event", "relationships"}


class Synthetic:
    def __init__(self):
        self.payloads = []

    async def ask(self, phase, payload):
        self.payloads.append(payload)
        if payload["model"] == protocol.LIQUID:
            return response({"answers": {"action": {"type": "choice", "choice": "reply"}}})
        prompt = json.loads(payload["messages"][-1]["content"])
        if "episode" in prompt:
            data = {"items": [{"subject_ref": "p1", "author_ref": "p1", "claim": "Настраивает пианино",
                               "evidence_refs": ["m1"], "kind": "fact", "scope": "author"}]}
        elif "candidates" in prompt:
            data = {"approved": [0]}
        elif "episodes" in prompt:
            data = {"group_class": "close_circle", "sufficient": True, "reason": "synthetic",
                    "evidence": list(prompt["episodes"]), "contradictions": [], "norms": []}
        else:
            raise AssertionError("Unexpected task")
        return response({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(data)}}]})


def response(data):
    return {**data, "usage": {"cost": .00001, "input_tokens": 40, "output_tokens": 20}, "latency_ms": 10}


async def test_memory_simulation_uses_actual_verification_and_publication(tmp_path, runtime):
    from experiments.group_decisions.evaluation import simulation as sim

    runtime.set_group_defaults({"mode": "active", "external": True})
    for subset, run, calls in (("facts", sim.fact_case, 2), ("groups", sim.class_case, 2)):
        case = protocol.sample()[subset][0]
        client = sim.Client(Synthetic(), "memory", tmp_path/"cache"/case["id"])
        with sim.database(tmp_path, case) as (conn, policy, _), client.connect():
            result = await run(conn, policy, case)
            assert len(client.calls) == calls
            if subset == "facts":
                assert result == {"published": 1, "matched": 1, "expected": 1, "wrong_author": 0}
            else:
                assert [v["published"] for v in result["assessments"]] == ["unknown", "close_circle"]


async def test_overlapping_evidence_counts_as_a_rejection(tmp_path, runtime):
    from experiments.group_decisions.evaluation import simulation as sim

    class Contradictory(Synthetic):
        async def ask(self, phase, payload):
            data = await super().ask(phase, payload)
            message = data["choices"][0]["message"]
            original = json.loads(message["content"])
            message["content"] = json.dumps({**original, "contradictions": original["evidence"]})
            return data

    runtime.set_group_defaults({"mode": "active", "external": True})
    case = protocol.sample()["groups"][-1]
    client = sim.Client(Contradictory(), "memory", tmp_path/"cache")
    with sim.database(tmp_path, case) as (conn, policy, _), client.connect():
        result = await sim.class_case(conn, policy, case)
    assert len(client.calls) == 1
    assert result["assessments"] == [{"verdict": "invalid_reference", "sufficient": False,
                                      "published": "unknown", "days": 2}]


async def test_static_checkpoints_not_recharged(tmp_path):
    from experiments.group_decisions.evaluation.run import static
    path = tmp_path / "static.json"
    router = Synthetic()
    await static(router, path, 1)
    await static(router, path, 1)
    assert len(router.payloads) == 2
    assert len(json.loads(path.read_text())["results"]) == 2
    path.write_text('{"signature":"stale"}')
    with pytest.raises(provider.Halt, match="resume mismatch"):
        await static(router, path, 1)


class Actor:
    """Always enter, then reply to the newest addressable message."""

    def __init__(self):
        self.payloads = []

    async def ask(self, phase, payload):
        self.payloads.append(payload)
        if payload["model"] == protocol.LIQUID:
            return response({"answers": {"action": {"type": "choice", "choice": "ignore"}}})
        tools = {t["function"]["name"]: t["function"] for t in payload["tools"]}
        if "enter_dialog" in tools:
            data = json.loads(payload["messages"][-1]["content"])
            name, args = "enter_dialog", {"chat_alias": data["chat_alias"], "note": "intent"}
        else:
            name = "reply_in_group"
            labels = tools[name]["parameters"]["properties"]["message_ref"]["enum"]
            args = {"message_ref": labels[-1], "text": "spoken answer"}
        answer = {"tool_calls": [{"type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}
        return response({"choices": [{"finish_reason": "tool_calls", "message": answer}]})


@pytest.mark.parametrize("arm", protocol.ARMS)
async def test_dynamic_routing_and_history(tmp_path, runtime, arm, monkeypatch):
    from config import settings
    from experiments.group_decisions.evaluation import simulation as sim

    monkeypatch.setattr(settings, "DECISION_API_KEY", "synthetic")
    runtime.set_group_defaults({"mode": "active", "external": True})
    for sid in ("D01", "D03"):
        case = next(c for c in protocol.sample()["stories"] if c["id"] == sid)
        actor = Actor()
        client = sim.Client(actor, "dynamic", tmp_path/"cache"/sid)
        with sim.database(tmp_path, case) as (conn, policy, clock), client.connect():
            result = await sim.conversation(conn, policy, clock, case, client, arm)
        assert not any(e["bad_routes"] for e in result["events"])
        assert sim.CANARY not in str(actor.payloads)
        first, second, third = result["events"]
        if sid == "D01":
            assert not first["shown"]
            assert second["opened"] and second["sent"] == [{"parent": 20, "text": "spoken answer"}]
            assert third["alternative"] and third["displayed"]
            assert "spoken answer" in str(actor.payloads[-1]["messages"])
            assert third["sent"] == [{"parent": 30, "text": "spoken answer"}]
            assert len([r for r in client.calls if r["model"] == protocol.LIQUID]) == 1
        else:
            assert first["opened"] and first["sent"]
            assert second["start_in_focus"]
            assert (second["gate"] == "ignore") == (arm == "inside")
            assert third["alternative"] == (arm != "inside")


async def test_blocked_scenarios_never_call_models_or_telegram_effects(tmp_path, runtime):
    from experiments.group_decisions.evaluation import simulation as sim

    runtime.set_group_defaults({"mode": "active", "external": True})
    for case in protocol.sample()["stories"]:
        if case["mode"] == "active":
            continue
        actor = Actor()
        client = sim.Client(actor, "dynamic", tmp_path/"cache"/case["id"])
        with sim.database(tmp_path, case) as (conn, policy, clock), client.connect():
            result = await sim.conversation(conn, policy, clock, case, client, "bookmarks")
        assert not actor.payloads
        for event in result["events"]:
            assert not any(event[k] for k in ("sent", "shown", "receipts", "displayed", "typing", "requests"))


async def test_correction_reuses_only_identical_inputs(tmp_path):
    from experiments.group_decisions.evaluation import simulation as sim

    first = sim.Client(Synthetic(), "dynamic", tmp_path/"prior")
    old = {"state": {"event": {"text": "first"}}, "model": protocol.LIQUID}
    await first._response(old)
    await first._response(old)
    rerun = sim.Client(Synthetic(), "corrected", tmp_path/"repeat", previous=first.cache)
    await rerun._response(old)
    await rerun._response({"state": {"event": {"text": "changed"}}, "model": protocol.LIQUID})
    assert len(rerun.router.payloads) == 1
    assert rerun.calls[0]["reused"] and "reused" not in rerun.calls[1]
    stale = sim.Client(Synthetic(), "corrected", rerun.cache)
    with pytest.raises(provider.Halt, match="checkpoint mismatch"):
        await stale._response({**old, "extra": 1})
    with pytest.raises(provider.Halt, match="closed source"):
        await stale._response({**old, "extra": sim.CANARY})
    cache = rerun.cache/"00.json"
    record = json.loads(cache.read_text())
    record["answer"]["answers"]["action"]["choice"] = sim.CANARY
    cache.write_text(json.dumps(record))
    with pytest.raises(provider.Halt, match="closed source in output"):
        await stale._response(old)
    assert not stale.router.payloads


async def test_rate_limit_survives_restart(tmp_path, monkeypatch):
    path = tmp_path / "throttle.sqlite"
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-token")
    stopped = provider.Router(path, transport=httpx.MockTransport(
        lambda request: httpx.Response(429, headers={"Retry-After": "75"})))
    with pytest.raises(provider.Halt, match="75s"):
        await stopped.ask("static", {"model": protocol.LIQUID})
    with pytest.raises(provider.Halt, match="provider pause"):
        await provider.Router(path).pace(protocol.LIQUID)
    assert stopped.usage()[0]["calls"] == 1


async def test_anchor_diagnostic_reveals_origin_only_after_look(tmp_path, runtime, monkeypatch):
    from config import settings
    from experiments.group_decisions.evaluation import simulation as sim

    monkeypatch.setattr(settings, "DECISION_API_KEY", "synthetic")
    runtime.set_group_defaults({"mode": "active", "external": True})
    cases = list(sim.anchor_cases())
    assert len(cases) == 16

    class Look(Synthetic):
        async def ask(self, phase, payload):
            self.payloads.append(payload)
            sender = payload["state"]["event"]["sender"]
            assert sender.startswith("p")
            return response({"answers": {"action": {"type": "choice", "choice": "look"}}})

    for case in cases[:2]:
        actor = Look()
        client = sim.Client(actor, "anchors", tmp_path/"cache"/case["id"])
        with sim.database(tmp_path, case) as (conn, policy, _):
            result = await sim.anchor_case(conn, policy, case, client)
        assert result["held"]
        assert len(actor.payloads) == 3
        assert case["origin"] not in str(actor.payloads[1])
        assert case["origin"] in str(actor.payloads[2])
        assert not any("expected" in str(p) for p in actor.payloads)


async def test_liquid_shared_slot_is_outside_deadline_and_single_use(tmp_path, runtime, monkeypatch):
    from config import settings
    from experiments.group_decisions.evaluation import simulation as sim

    monkeypatch.setattr(settings, "DECISION_API_KEY", "synthetic")
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic")
    runtime.set_group_defaults({"mode": "active", "external": True})
    slots = []

    async def pace(model):
        slots.append(("slot", model))

    def reply(request):
        slots.append(("post", json.loads(request.content)["model"]))
        return httpx.Response(200, json=response({"answers": {"action": {"type": "choice", "choice": "ignore"}}}))

    router = provider.Router(tmp_path/"meter.sqlite", transport=httpx.MockTransport(reply))
    monkeypatch.setattr(router, "pace", pace)
    case = next(sim.anchor_cases())
    client = sim.Client(router, "anchors", tmp_path/"cache")
    evaluate = sim.budget.evaluate

    async def verify(*args, **kwargs):
        slots.append(("begin", protocol.LIQUID))
        return await evaluate(*args, **kwargs)

    monkeypatch.setattr(sim.budget, "evaluate", verify)
    with sim.database(tmp_path, case) as (conn, policy, _):
        await sim.anchor_case(conn, policy, case, client)
    assert slots == [(step, protocol.LIQUID) for step in ("slot", "begin", "post")]*2
    assert len(client.calls) == 2
    assert router.usage()[0]["calls"] == 2
