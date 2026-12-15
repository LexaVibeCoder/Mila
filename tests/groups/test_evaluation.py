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
