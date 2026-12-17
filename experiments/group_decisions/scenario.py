"""Scripted model queues and synthetic group scenarios."""

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, replace
from itertools import count

from .replay import ACTIONS
from .simulator import Conversation, Simulator, Snapshot, TDLibEvent, print_trace


MODEL_DECISIONS = {
    "liquid": ACTIONS,
    "main": ("silent", "send_message", "enter_dialog"),
}


@dataclass(frozen=True)
class ModelOutcome:
    """A model decision or error, with a delay measured from request start."""

    delay: int
    decision: str | None = None
    error: str | None = None
    text: str | None = None

    def __post_init__(self) -> None:
        if type(self.delay) is not int or self.delay < 0:
            raise ValueError("model delay must be a non-negative integer")
        if (self.decision is None) == (self.error is None):
            raise ValueError("set exactly one of decision and error")
        for value in (self.decision, self.error, self.text):
            if value is not None and (not isinstance(value, str) or not value):
                raise ValueError("decision, error and text must be non-empty strings when set")
        if (self.decision == "send_message") != (self.text is not None):
            raise ValueError("text is required for send_message and otherwise unused")

    def _validate_for(self, model: str) -> None:
        if self.decision is not None and self.decision not in MODEL_DECISIONS[model]:
            raise ValueError(f"{self.decision!r} is not a {model} decision")


@dataclass(frozen=True)
class ModelRequest:
    """The model, original address and virtual times for a queued request."""

    request_id: int
    model: str
    conversation: Conversation
    message_id: str
    submitted_at: int
    started_at: int | None = None
    completes_at: int | None = None


@dataclass(frozen=True)
class ModelResult:
    """The scripted outcome and whether the scenario accepted it."""

    request: ModelRequest
    finished_at: int
    status: str
    outcome: ModelOutcome | None
    reason: str | None = None


@dataclass(frozen=True)
class ScenarioSnapshot(Snapshot):
    """Immutable focus, controls and model queue state for one trace step."""

    focus: Conversation | None
    focus_generation: int
    muted: tuple[Conversation, ...]
    sleeping: bool
    queued: tuple[ModelRequest, ...]
    in_flight: tuple[ModelRequest, ...]
    completed: tuple[ModelResult, ...]


@dataclass(frozen=True)
class _Work:
    request: ModelRequest
    event: TDLibEvent
    outcome: ModelOutcome
    main: ModelOutcome | None
    focus_generation: int
    mute_generation: int
    sleep_generation: int


class Scenario(Simulator):
    """Drive a few model and control paths on the offline simulator."""

    def __init__(
        self,
        *,
        private_chats: Iterable[Conversation] = (),
        focus: Conversation | None = None,
        liquid_slots: int = 2,
        main_slots: int = 2,
    ) -> None:
        super().__init__()
        self._private = frozenset(private_chats)
        if any(not isinstance(chat, Conversation) for chat in self._private):
            raise TypeError("private chats must be Conversation objects")
        if focus is not None and not isinstance(focus, Conversation):
            raise TypeError("focus must be a Conversation or None")
        self._slots = {"liquid": liquid_slots, "main": main_slots}
        if any(type(slots) is not int or slots < 1 for slots in self._slots.values()):
            raise ValueError("each model needs at least one slot")
        self._focus = focus
        self._focus_generation = 0
        self._muted: set[Conversation] = set()
        self._mute_generations: dict[Conversation, int] = {}
        self._sleeping = False
        self._sleep_generation = 0
        self._ids = count(1)
        self._queued: dict[str, deque[_Work]] = {model: deque() for model in self._slots}
        self._in_flight: dict[str, dict[int, ModelRequest]] = {model: {} for model in self._slots}
        self._start_pending: set[str] = set()
        self._completed: list[ModelResult] = []

    def snapshot(self) -> ScenarioSnapshot:
        """Return the controls and requests after a scenario action."""
        base = super().snapshot()
        queued = sorted(
            (work.request for queue in self._queued.values() for work in queue),
            key=lambda request: request.request_id,
        )
        in_flight = sorted(
            (request for requests in self._in_flight.values() for request in requests.values()),
            key=lambda request: request.request_id,
        )
        return ScenarioSnapshot(
            pending=base.pending, received=base.received, reads=base.reads, deliveries=base.deliveries,
            focus=self._focus, focus_generation=self._focus_generation,
            muted=tuple(sorted(self._muted, key=lambda chat: (chat.chat_id, chat.topic_id))),
            sleeping=self._sleeping,
            queued=tuple(queued), in_flight=tuple(in_flight), completed=tuple(self._completed),
        )

    def schedule_update(
        self,
        at: int,
        event: TDLibEvent,
        *,
        liquid: ModelOutcome | None = None,
        main: ModelOutcome | None = None,
    ) -> None:
        """Schedule an update and the available scripted model responses."""
        for model, outcome in (("liquid", liquid), ("main", main)):
            if outcome is not None:
                if not isinstance(outcome, ModelOutcome):
                    raise TypeError(f"{model} must be a ModelOutcome")
                outcome._validate_for(model)
        self._schedule_update(at, event, lambda sim, update: self._receive(update, liquid, main))

    def schedule_focus(self, at: int, conversation: Conversation | None) -> None:
        """Schedule a focus transition, or leave the active conversation."""
        if conversation is not None and not isinstance(conversation, Conversation):
            raise TypeError("focus must be a Conversation or None")
        self.schedule(at, "focus", lambda sim: self._set_focus(conversation))

    def schedule_mute(self, at: int, conversation: Conversation, enabled: bool = True) -> None:
        """Schedule a mute or unmute of one conversation."""
        if not isinstance(conversation, Conversation) or type(enabled) is not bool:
            raise TypeError("mute requires a Conversation and a boolean")
        self.schedule(
            at, "mute" if enabled else "unmute", lambda sim: self._set_mute(conversation, enabled),
        )

    def schedule_sleep(self, at: int, sleeping: bool = True) -> None:
        """Schedule sleep or waking without restoring any previous focus."""
        if type(sleeping) is not bool:
            raise TypeError("sleeping must be a boolean")
        self.schedule(at, "sleep" if sleeping else "wake", lambda sim: self._set_sleep(sleeping))

    def _set_focus(self, conversation: Conversation | None) -> None:
        if conversation is not None and (self._sleeping or conversation in self._muted):
            return
        if conversation != self._focus:
            self._focus = conversation
            self._focus_generation += 1

    def _set_mute(self, conversation: Conversation, enabled: bool) -> None:
        if enabled == (conversation in self._muted):
            return
        self._mute_generations[conversation] = self._mute_generations.get(conversation, 0) + 1
        if enabled:
            self._muted.add(conversation)
            if self._focus == conversation:
                self._set_focus(None)
        else:
            self._muted.remove(conversation)

    def _set_sleep(self, sleeping: bool) -> None:
        if sleeping == self._sleeping:
            return
        self._sleeping = sleeping
        self._sleep_generation += 1
        if sleeping:
            self._set_focus(None)

    def _receive(
        self, event: TDLibEvent, liquid: ModelOutcome | None, main: ModelOutcome | None,
    ) -> None:
        chat = event.conversation
        if event.kind != "message" or self._sleeping or chat in self._muted:
            return
        saved = event.saved_decision
        if chat == self._focus or chat in self._private or (saved and saved.direct_address):
            self._submit("main", event, main)
        else:
            if liquid is None and saved is not None:
                liquid = ModelOutcome(0, decision=saved.prediction)
            self._submit("liquid", event, liquid, main=main)

    def _submit(
        self, model: str, event: TDLibEvent, outcome: ModelOutcome | None,
        *, main: ModelOutcome | None = None,
    ) -> None:
        if outcome is None:
            return
        request = ModelRequest(
            next(self._ids), model, event.conversation, event.message_id, self.now,
        )
        self._queued[model].append(_Work(
            request=request, event=event, outcome=outcome, main=main,
            focus_generation=self._focus_generation,
            mute_generation=self._mute_generations.get(event.conversation, 0),
            sleep_generation=self._sleep_generation,
        ))
        self._schedule_start(model)

    def _schedule_start(self, model: str) -> None:
        if (
            self._queued[model] and len(self._in_flight[model]) < self._slots[model]
            and model not in self._start_pending
        ):
            self._start_pending.add(model)
            self.schedule(self.now, f"{model}.start", lambda sim: self._start(model))

    def _start(self, model: str) -> None:
        self._start_pending.remove(model)
        queued, in_flight = self._queued[model], self._in_flight[model]
        while queued and len(in_flight) < self._slots[model]:
            work = queued.popleft()
            reason = self._blocked_by(work)
            if reason:
                self._completed.append(ModelResult(work.request, self.now, "stale", None, reason))
                continue
            finishes = self.now + work.outcome.delay
            request = replace(work.request, started_at=self.now, completes_at=finishes)
            in_flight[request.request_id] = request
            self.schedule(
                finishes, f"{model}.complete",
                lambda sim, work=work, request=request: self._finish(work, request),
            )

    def _blocked_by(self, work: _Work) -> str | None:
        chat = work.request.conversation
        if self._sleeping or self._sleep_generation != work.sleep_generation:
            return "sleep"
        if chat in self._muted or self._mute_generations.get(chat, 0) != work.mute_generation:
            return "mute"
        if self._focus_generation != work.focus_generation:
            return "focus"
        return None

    def _finish(self, work: _Work, request: ModelRequest) -> None:
        model = request.model
        del self._in_flight[model][request.request_id]
        outcome = work.outcome
        reason = self._blocked_by(work)
        if reason:
            status = "stale"
        elif outcome.error is not None:
            status = "error"
        else:
            status = "applied"
            self._apply(work)
        self._completed.append(ModelResult(request, self.now, status, outcome, reason))
        self._schedule_start(model)

    def _apply(self, work: _Work) -> None:
        decision = work.outcome.decision
        event = work.event
        if work.request.model == "liquid":
            if decision == "reply":
                self._submit("main", event, work.main)
        elif decision == "enter_dialog":
            self._set_focus(event.conversation)
            if event.conversation not in self._private:
                self.tdlib.read(event.conversation, event.message_id)
        elif decision == "send_message":
            chat = event.conversation
            brush_off = chat != self._focus and chat not in self._private
            if not brush_off:
                self.tdlib.read(chat, event.message_id)
            text = work.outcome.text
            assert text is not None
            self.tdlib.deliver(chat, f"out-{work.request.request_id}", text)
            if brush_off:
                self.tdlib.read(chat, event.message_id)


def three_chat_scenario() -> Scenario:
    """Prepare a private chat and two topics with overlapping model requests."""
    private = Conversation("private-1")
    first = Conversation("group-1", "topic-1")
    second = Conversation("group-1", "topic-2")
    scenario = Scenario(private_chats=(private,), focus=private)
    scenario.schedule_update(
        0, TDLibEvent(private, "old-private"), main=ModelOutcome(12, decision="send_message", text="old"),
    )
    scenario.schedule_update(1, TDLibEvent(first, "old-topic"), liquid=ModelOutcome(12, decision="reply"))
    scenario.schedule_update(
        2, TDLibEvent(second, "quick-topic"), liquid=ModelOutcome(1, decision="reply"),
        main=ModelOutcome(1, decision="send_message", text="alpha"),
    )
    scenario.schedule_update(3, TDLibEvent(first, "liquid-error"), liquid=ModelOutcome(1, error="429"))
    scenario.schedule_update(
        4, TDLibEvent(private, "quick-private"), main=ModelOutcome(1, decision="send_message", text="beta"),
    )
    scenario.schedule_update(
        5, TDLibEvent(second, "main-error"), liquid=ModelOutcome(0, decision="reply"),
        main=ModelOutcome(1, error="timeout"),
    )
    scenario.schedule_focus(7, first)
    scenario.schedule_focus(8, private)
    scenario.schedule_mute(9, first)
    scenario.schedule_update(9, TDLibEvent(first, "during-mute"), liquid=ModelOutcome(0, decision="reply"))
    scenario.schedule_mute(10, first, False)
    scenario.schedule_update(
        11, TDLibEvent(private, "before-sleep"), main=ModelOutcome(7, decision="send_message", text="old"),
    )
    scenario.schedule_sleep(14)
    scenario.schedule_update(
        14, TDLibEvent(second, "during-sleep"), liquid=ModelOutcome(0, decision="reply"),
    )
    scenario.schedule_sleep(15, False)
    scenario.schedule_update(
        16, TDLibEvent(private, "after-wake"), main=ModelOutcome(0, decision="send_message", text="gamma"),
    )
    return scenario


if __name__ == "__main__":
    print_trace(three_chat_scenario().run())
