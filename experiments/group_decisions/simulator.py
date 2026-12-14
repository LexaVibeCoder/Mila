"""Deterministic offline event loop and TDLib stand-in for group scenarios."""

import argparse
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from heapq import heappop, heappush
from itertools import count

from .replay import DATASETS, ReplayEvent, load_saved_events


def _validate_id(value: str, name: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")


@dataclass(frozen=True)
class Conversation:
    """A chat and its topic, with '0' for chats without topics."""

    chat_id: str
    topic_id: str = "0"

    def __post_init__(self) -> None:
        _validate_id(self.chat_id, "chat_id")
        _validate_id(self.topic_id, "topic_id")


@dataclass(frozen=True)
class TDLibEvent:
    """A synthetic update with a stable message identity within its conversation."""

    conversation: Conversation
    message_id: str
    text: str = ""
    kind: str = "message"
    saved_decision: ReplayEvent | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.conversation, Conversation):
            raise TypeError("conversation must be a Conversation")
        _validate_id(self.message_id, "message_id")
        _validate_id(self.kind, "kind")
        if not isinstance(self.text, str):
            raise TypeError("text must be a string")
        if self.saved_decision is not None and not isinstance(self.saved_decision, ReplayEvent):
            raise TypeError("saved_decision must be a ReplayEvent")


@dataclass(frozen=True)
class TDLibEffect:
    """A read or delivery recorded locally during a scheduled action."""

    kind: str
    conversation: Conversation
    message_id: str
    text: str | None = None


class TDLibStub:
    """Keep simulated reads and deliveries in memory."""

    def __init__(self, is_dispatching: Callable[[], bool]) -> None:
        self._is_dispatching = is_dispatching
        self._effects: list[TDLibEffect] = []
        self._reads = 0

    @property
    def effects(self) -> tuple[TDLibEffect, ...]:
        """Return the recorded effects in dispatch order."""
        return tuple(self._effects)

    def read(self, conversation: Conversation, message_id: str) -> None:
        """Record a simulated read for one message."""
        self._record("read", conversation, message_id)
        self._reads += 1

    def deliver(self, conversation: Conversation, message_id: str, text: str) -> None:
        """Record a simulated delivery to the specified chat and topic."""
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        self._record("delivery", conversation, message_id, text)

    def _record(
        self, kind: str, conversation: Conversation, message_id: str, text: str | None = None,
    ) -> None:
        if not self._is_dispatching():
            raise RuntimeError("TDLib effects must be recorded during a scheduled action")
        if not isinstance(conversation, Conversation):
            raise TypeError("conversation must be a Conversation")
        _validate_id(message_id, "message_id")
        self._effects.append(TDLibEffect(kind, conversation, message_id, text))


@dataclass(frozen=True)
class Snapshot:
    """Simulator state at the end of one action."""

    pending: int
    received: int
    reads: int
    deliveries: int


@dataclass(frozen=True)
class TraceStep:
    """The input, state and new effects for one scheduled action."""

    at: int
    order: int
    action: str
    event: TDLibEvent | None
    state: Snapshot
    effects: tuple[TDLibEffect, ...]
    failure: str | None = None


@dataclass(order=True)
class _ScheduledAction:
    at: int
    order: int
    name: str = field(compare=False)
    callback: Callable[["Simulator"], None] = field(compare=False)
    event: TDLibEvent | None = field(compare=False)


class Simulator:
    """Run scheduled callbacks and updates on one virtual clock."""

    def __init__(self, on_update: Callable[["Simulator", TDLibEvent], None] | None = None) -> None:
        self._now = 0
        self._order = count()
        self._pending: list[_ScheduledAction] = []
        self._trace: list[TraceStep] = []
        self._received = 0
        self._running = False
        self._failed = False
        self._on_update = on_update
        self.tdlib = TDLibStub(lambda: self._running)

    @property
    def now(self) -> int:
        """Return the current tick."""
        return self._now

    @property
    def trace(self) -> tuple[TraceStep, ...]:
        """Return an immutable copy of the trace so far."""
        return tuple(self._trace)

    def snapshot(self) -> Snapshot:
        """Summarize pending actions, input updates and simulated effects."""
        return Snapshot(
            pending=len(self._pending),
            received=self._received,
            reads=self.tdlib._reads,
            deliveries=len(self.tdlib._effects) - self.tdlib._reads,
        )

    def _validate_time(self, at: int) -> None:
        if type(at) is not int or at < self.now:
            raise ValueError(f"time must be an integer tick at or after {self.now}")

    def schedule(self, at: int, action: str, callback: Callable[["Simulator"], None]) -> None:
        """Schedule a callback at an absolute tick."""
        self._schedule(at, action, callback)

    def schedule_update(self, at: int, event: TDLibEvent) -> None:
        """Schedule a synthetic TDLib update for the configured handler."""
        self._schedule_update(at, event, self._on_update)

    def _schedule_update(
        self,
        at: int,
        event: TDLibEvent,
        on_update: Callable[["Simulator", TDLibEvent], None] | None,
    ) -> None:
        if not isinstance(event, TDLibEvent):
            raise TypeError("event must be a TDLibEvent")

        def receive(sim: Simulator) -> None:
            sim._received += 1
            if on_update is not None:
                on_update(sim, event)

        self._schedule(at, "tdlib", receive, event)

    def _schedule(
        self,
        at: int,
        name: str,
        callback: Callable[["Simulator"], None],
        event: TDLibEvent | None = None,
    ) -> None:
        if self._failed:
            raise RuntimeError("cannot schedule actions after a failed callback")
        self._validate_time(at)
        _validate_id(name, "action name")
        if not callable(callback):
            raise TypeError("callback must be callable")
        heappush(self._pending, _ScheduledAction(at, next(self._order), name, callback, event))

    def run(self, until: int | None = None) -> tuple[TraceStep, ...]:
        """Run through a tick inclusively, or until no action remains."""
        if self._running:
            raise RuntimeError("cannot run the simulator inside a scheduled action")
        if self._failed:
            raise RuntimeError("cannot resume after a failed callback")
        if until is not None:
            self._validate_time(until)
        self._running = True
        try:
            while self._pending and (until is None or self._pending[0].at <= until):
                entry = heappop(self._pending)
                self._now = entry.at
                effects_before = len(self.tdlib._effects)
                failure = None
                try:
                    entry.callback(self)
                except BaseException as exc:
                    self._failed = True
                    failure = type(exc).__name__
                    raise
                finally:
                    self._trace.append(TraceStep(
                        at=self.now,
                        order=entry.order,
                        action=entry.name,
                        event=entry.event,
                        state=self.snapshot(),
                        effects=tuple(self.tdlib._effects[effects_before:]),
                        failure=failure,
                    ))
            if until is not None:
                self._now = until
        finally:
            self._running = False
        return self.trace


def saved_updates(dataset: str) -> tuple[TDLibEvent, ...]:
    """Adapt saved case IDs and decisions to TDLib updates in dataset order."""
    conversation = Conversation(f"saved-{dataset}")
    return tuple(
        TDLibEvent(conversation, decision.case_id, saved_decision=decision)
        for decision in load_saved_events(dataset)
    )


def print_trace(trace: tuple[TraceStep, ...]) -> None:
    """Write a trace as JSON Lines to standard output."""
    for step in trace:
        print(json.dumps(asdict(step), ensure_ascii=False))


def main() -> int:
    """Print a deterministic JSON Lines trace of a saved dataset."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", choices=DATASETS)
    args = parser.parse_args()
    try:
        updates = saved_updates(args.dataset)
    except ValueError as exc:
        parser.error(str(exc))
    simulator = Simulator()
    for at, event in enumerate(updates):
        simulator.schedule_update(at, event)
    print_trace(simulator.run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
