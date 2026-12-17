import json
import socket
from pathlib import Path

import pytest

from experiments.group_decisions.scenario import ModelOutcome, Scenario, three_chat_scenario
from experiments.group_decisions.simulator import Conversation, Simulator, TDLibEvent, saved_updates


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("The group simulator attempted a network operation")

    for lookup in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr", "getnameinfo"):
        monkeypatch.setattr(socket, lookup, blocked)
    for operation in ("__init__", "connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, operation, blocked)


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


@pytest.mark.parametrize(("dataset", "expected_main_requests"), [("main", 49), ("low", 4)])
def test_scenario_routes_saved_decisions_without_explicit_liquid_responses(dataset, expected_main_requests):
    main_requests = 0
    for event in saved_updates(dataset):
        decision = event.saved_decision
        scenario = Scenario()
        scenario.schedule_update(0, event, main=ModelOutcome(0, decision="silent"))
        results = scenario.run()[-1].state.completed

        assert all(result.status == "applied" for result in results)
        assert all(result.request.message_id == event.message_id for result in results)
        assert all(result.request.conversation == event.conversation for result in results)
        expected = [] if decision.direct_address else [("liquid", decision.prediction)]
        if decision.direct_address or decision.prediction == "reply":
            expected.append(("main", "silent"))
        assert [(result.request.model, result.outcome.decision) for result in results] == expected
        assert not scenario.tdlib.effects
        main_requests += sum(result.request.model == "main" for result in results)

    assert main_requests == expected_main_requests


def test_three_chat_model_scenario_repeats_and_records_out_of_order_results():
    scenario = three_chat_scenario()
    initial_trace = scenario.run(until=4)
    trace = scenario.run()
    assert trace == three_chat_scenario().run()
    assert initial_trace == trace[:len(initial_trace)]
    assert initial_trace[-1].state.completed != trace[-1].state.completed
    assert all(step.failure is None for step in trace)

    results = trace[-1].state.completed
    by_message = {(result.request.model, result.request.message_id): result for result in results}
    for model, fast_id, slow_id in (
        ("liquid", "quick-topic", "old-topic"),
        ("main", "quick-private", "old-private"),
    ):
        fast = by_message[model, fast_id]
        slow = by_message[model, slow_id]
        assert slow.request.started_at < fast.request.started_at < fast.finished_at < slow.finished_at
        assert fast.status == "applied"
        assert slow.status == "stale"
        assert results.index(fast) < results.index(slow)

    assert [(result.request.model, result.outcome.error) for result in results if result.status == "error"] == [
        ("liquid", "429"), ("main", "timeout"),
    ]
    assert [(result.request.message_id, result.reason) for result in results if result.status == "stale"] == [
        ("old-private", "focus"), ("old-topic", "mute"), ("before-sleep", "sleep"),
    ]
    assert {"during-mute", "during-sleep"}.isdisjoint(result.request.message_id for result in results)
    assert not trace[-1].state.queued
    assert not trace[-1].state.in_flight

    private = Conversation("private-1")
    first = Conversation("group-1", "topic-1")
    second = Conversation("group-1", "topic-2")
    assert [(step.state.focus, step.state.focus_generation) for step in trace if step.action == "focus"] == [
        (first, 1), (private, 2),
    ]
    assert {step.event.conversation for step in trace if step.event is not None} == {private, first, second}
    assert [(effect.conversation, effect.text) for effect in scenario.tdlib.effects if effect.kind == "delivery"] == [
        (second, "alpha"), (private, "beta"), (private, "gamma"),
    ]
    assert [(effect.conversation, effect.message_id) for effect in scenario.tdlib.effects if effect.kind == "read"] == [
        (second, "quick-topic"), (private, "quick-private"), (private, "after-wake"),
    ]
    topic_reply = next(step for step in trace if any(effect.conversation == second for effect in step.effects))
    assert topic_reply.state.focus == private
    assert [effect.kind for effect in topic_reply.effects] == ["delivery", "read"]


@pytest.mark.parametrize(("model", "decision"), [("liquid", "look"), ("main", "silent")])
def test_model_capacity_and_same_tick_completion_order(model, decision):
    private = Conversation("chat-1")
    target = private if model == "main" else Conversation("group-1", "topic-1")
    scenario = Scenario(private_chats=(private,), focus=private, liquid_slots=2, main_slots=2)
    for message_id, delay in (("msg-b", 4), ("msg-a", 4), ("msg-c", 0)):
        scenario.schedule_update(1, TDLibEvent(target, message_id), **{model: ModelOutcome(delay, decision=decision)})

    initial_trace = scenario.run(until=1)
    waiting = initial_trace[-1].state
    assert [request.message_id for request in waiting.in_flight] == ["msg-b", "msg-a"]
    assert [request.message_id for request in waiting.queued] == ["msg-c"]
    assert waiting.queued[0].started_at is None
    assert not waiting.completed

    trace = scenario.run()
    completed = trace[-1].state.completed
    assert [(result.request.message_id, result.request.started_at, result.finished_at) for result in completed] == [
        ("msg-b", 1, 5), ("msg-a", 1, 5), ("msg-c", 5, 5),
    ]
    assert all(result.status == "applied" for result in completed)
    assert not scenario.tdlib.effects
    assert initial_trace == trace[:len(initial_trace)]


@pytest.mark.parametrize("control", ["focus", "mute", "sleep"])
def test_control_transitions_invalidate_queued_and_in_flight_requests(control):
    private = Conversation("chat-1")
    scenario = Scenario(private_chats=(private,), focus=private, main_slots=1)
    for at, message_id, delay, text in ((0, "running", 5, "old"), (1, "queued", 0, "old"), (4, "new", 0, "new")):
        scenario.schedule_update(
            at, TDLibEvent(private, message_id), main=ModelOutcome(delay, decision="send_message", text=text),
        )
    if control == "focus":
        scenario.schedule_focus(2, Conversation("group-1", "topic-1"))
        scenario.schedule_focus(3, private)
    elif control == "mute":
        scenario.schedule_mute(2, private)
        scenario.schedule_mute(3, private, False)
    else:
        scenario.schedule_sleep(2)
        scenario.schedule_sleep(3, False)

    pending = scenario.run(until=1)[-1].state
    assert [request.message_id for request in pending.in_flight] == ["running"]
    assert [request.message_id for request in pending.queued] == ["queued"]
    intermediate = scenario.run(until=2)[-1].state
    if control == "focus":
        assert intermediate.focus != private
    else:
        assert intermediate.focus is None
    assert (private in intermediate.muted) == (control == "mute")
    assert intermediate.sleeping == (control == "sleep")
    results = scenario.run()[-1].state.completed
    assert [(result.request.message_id, result.status, result.reason) for result in results] == [
        ("running", "stale", control), ("queued", "stale", control), ("new", "applied", None),
    ]
    assert results[0].finished_at == 5
    assert results[0].outcome.decision == "send_message"
    assert results[1].request.started_at is None
    assert results[1].request.completes_at is None
    assert results[1].outcome is None
    assert results[2].request.started_at == results[2].finished_at == 5
    assert [(effect.kind, effect.conversation, effect.text) for effect in scenario.tdlib.effects] == [
        ("read", private, None), ("delivery", private, "new"),
    ]
    assert scenario.tdlib.effects[0].message_id == "new"


def test_enter_dialog_applies_on_completion_then_routes_focus_without_liquid():
    first = Conversation("group-1", "topic-1")
    second = Conversation("group-1", "topic-2")
    scenario = Scenario(focus=second)
    scenario.schedule_update(
        0, TDLibEvent(first, "prompt"), liquid=ModelOutcome(0, decision="reply"),
        main=ModelOutcome(2, decision="enter_dialog"),
    )
    scenario.schedule_update(
        3, TDLibEvent(first, "follow-up"), liquid=ModelOutcome(0, error="unexpected"),
        main=ModelOutcome(0, decision="send_message", text="response"),
    )

    assert scenario.run(until=1)[-1].state.focus == second
    trace = scenario.run()
    final = trace[-1].state
    assert final.focus == first
    assert final.focus_generation == 1
    assert [(result.request.model, result.request.message_id, result.status) for result in final.completed] == [
        ("liquid", "prompt", "applied"), ("main", "prompt", "applied"), ("main", "follow-up", "applied"),
    ]
    assert [(effect.kind, effect.conversation, effect.text) for effect in scenario.tdlib.effects] == [
        ("read", first, None), ("read", first, None), ("delivery", first, "response"),
    ]
    assert [e.message_id for e in scenario.tdlib.effects if e.kind == "read"] == ["prompt", "follow-up"]


def test_unexpected_callback_failure_records_effects_and_ends_the_run():
    conversation = Conversation("chat-1")
    event = TDLibEvent(conversation, "in-1")

    def broken_update(sim, update):
        sim.tdlib.read(update.conversation, update.message_id)
        raise ValueError("synthetic callback failure")

    sim = Simulator(on_update=broken_update)
    sim.schedule_update(1, event)
    sim.schedule(2, "reply", lambda sim: sim.tdlib.deliver(conversation, "out-1", "alpha"))
    with pytest.raises(ValueError, match="synthetic callback failure"):
        sim.run()

    (step,) = sim.trace
    assert (step.at, step.event, step.failure) == (1, event, "ValueError")
    assert step.state.pending == 1
    assert step.state.reads == 1
    assert step.state.deliveries == 0
    assert step.effects == sim.tdlib.effects
    assert [effect.message_id for effect in step.effects] == ["in-1"]
    with pytest.raises(RuntimeError):
        sim.run()
    with pytest.raises(RuntimeError):
        sim.schedule_update(3, event)
    assert sim.trace == (step,)
