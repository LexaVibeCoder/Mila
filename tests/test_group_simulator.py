import json
import socket
from pathlib import Path

import pytest

from experiments.group_decisions.simulator import Conversation, Simulator, TDLibEvent, saved_updates


@pytest.fixture
def forbid_network(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("The group simulator attempted a network operation")

    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    for operation in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, operation, blocked)


@pytest.mark.usefixtures("forbid_network")
def test_synthetic_trace_is_repeatable_and_keeps_topics_separate():
    private = Conversation("chat-1")
    first_topic = Conversation("group-1", "topic-1")
    second_topic = Conversation("group-1", "topic-2")
    private_event = TDLibEvent(private, "in-1", "alpha")
    first_event = TDLibEvent(first_topic, "in-1", "beta")
    second_event = TDLibEvent(second_topic, "in-1", "gamma", kind="edit")

    def on_update(sim, event):
        sim.tdlib.read(event.conversation, event.message_id)
        if event == first_event:
            sim.schedule(
                sim.now,
                "reply",
                lambda active: active.tdlib.deliver(event.conversation, "out-1", "delta"),
            )

    def run_scenario():
        sim = Simulator(on_update=on_update)
        sim.schedule_update(5, first_event)
        sim.schedule_update(2, private_event)
        sim.schedule_update(5, second_event)
        trace = sim.run()
        assert tuple(effect for step in trace for effect in step.effects) == sim.tdlib.effects
        return trace

    trace = run_scenario()
    assert trace == run_scenario()
    assert [(step.at, step.order, step.action, step.event) for step in trace] == [
        (2, 1, "tdlib", private_event),
        (5, 0, "tdlib", first_event),
        (5, 2, "tdlib", second_event),
        (5, 3, "reply", None),
    ]
    assert [
        [(effect.kind, effect.conversation, effect.message_id, effect.text) for effect in step.effects]
        for step in trace
    ] == [
        [("read", private, "in-1", None)],
        [("read", first_topic, "in-1", None)],
        [("read", second_topic, "in-1", None)],
        [("delivery", first_topic, "out-1", "delta")],
    ]
    assert [
        (step.state.pending, step.state.received, step.state.reads, step.state.deliveries)
        for step in trace
    ] == [(2, 1, 1, 0), (2, 2, 2, 0), (1, 3, 3, 0), (0, 3, 3, 1)]


def test_virtual_clock_can_pause_and_resume_without_changing_past_snapshots():
    conversation = Conversation("chat-1")

    def on_update(sim, event):
        sim.tdlib.read(event.conversation, event.message_id)

    sim = Simulator(on_update=on_update)
    sim.schedule_update(3, TDLibEvent(conversation, "in-1"))
    sim.schedule(8, "reply", lambda sim: sim.tdlib.deliver(conversation, "out-1", "alpha"))

    assert sim.now == 0
    assert sim.run(until=2) == ()
    assert sim.now == 2
    initial_trace = sim.run(until=3)
    assert [step.at for step in initial_trace] == [3]
    assert sim.now == 3

    complete_trace = sim.run(until=10)
    assert sim.now == 10
    assert [step.at for step in complete_trace] == [3, 8]
    assert len(initial_trace) == 1
    assert initial_trace == complete_trace[:1]
    assert initial_trace[0].state.pending == 1
    assert initial_trace[0].state.deliveries == 0
    assert [effect.kind for effect in initial_trace[0].effects] == ["read"]
    assert sim.snapshot().pending == 0
    assert sim.snapshot().deliveries == 1


@pytest.mark.parametrize("invalid_tick", [-1, 2, 3.5, True, "3"])
def test_invalid_tick_does_not_change_clock_or_queue(invalid_tick):
    sim = Simulator()
    event = TDLibEvent(Conversation("chat-1"), "in-1")
    sim.run(until=3)
    sim.schedule_update(4, event)

    with pytest.raises(ValueError):
        sim.schedule(invalid_tick, "invalid", lambda sim: None)
    with pytest.raises(ValueError):
        sim.schedule_update(invalid_tick, event)
    with pytest.raises(ValueError):
        sim.run(until=invalid_tick)

    assert sim.now == 3
    assert [(step.at, step.action) for step in sim.run()] == [(4, "tdlib")]


@pytest.mark.usefixtures("forbid_network")
@pytest.mark.parametrize(
    ("dataset", "filename", "total", "with_look", "reply_or_address"),
    [("main", "cases.json", 120, 93, 49), ("low", "low_activity.json", 60, 40, 4)],
)
def test_saved_decisions_flow_into_every_simulated_update(
    dataset, filename, total, with_look, reply_or_address,
):
    data = Path(__file__).resolve().parents[1] / "experiments" / "group_decisions"
    cases = json.loads((data / filename).read_text(encoding="utf-8"))
    predictions = json.loads((data / "top_models_results.json").read_text(encoding="utf-8"))["results"]

    def replay():
        sim = Simulator()
        for at, update in enumerate(saved_updates(dataset)):
            sim.schedule_update(at, update)
        return sim.run()

    trace = replay()
    assert trace == replay()
    assert [step.at for step in trace] == list(range(total))
    assert [step.event.message_id for step in trace] == [case["id"] for case in cases]
    decisions = [step.event.saved_decision for step in trace]
    for step, case in zip(trace, cases, strict=True):
        decision = step.event.saved_decision
        original_event = case["event"]
        key = f"liquid/d1.3-ultra|{dataset}|history|{case['id']}"
        assert decision.case_id == case["id"]
        assert decision.label == case["label"]
        assert decision.prediction == predictions[key]["prediction"]
        assert decision.direct_address == (
            original_event["reply_to"] == "Мила" or "Мила" in original_event["mentions"]
        )
    assert sum(
        decision.prediction in {"reply", "look"} or decision.direct_address for decision in decisions
    ) == with_look
    assert sum(decision.prediction == "reply" or decision.direct_address for decision in decisions) == reply_or_address
