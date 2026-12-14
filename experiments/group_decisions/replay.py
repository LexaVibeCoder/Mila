#!/usr/bin/env python3
"""Reproduce the two notification policies on saved Liquid history decisions."""

import json
import sys
from dataclasses import dataclass
from pathlib import Path


HERE = Path(__file__).resolve().parent
MODEL = "liquid/d1.3-ultra"
ACTIONS = ("ignore", "look", "reply")
DATASETS = {"main": "cases.json", "low": "low_activity.json"}

# Values reported in the design, independent of the calculations below.
BASELINE = {
    "events": (120, 60),
    "gold_reply": (48, 4),
    "true_reply": (48, 4),
    "false_reply": (1, 0),
    "look": (44, 36),
    "look_on_ignore": (18, 30),
    "direct_address": (28, 3),
    "notify_also_on_look": (93, 40),
    "notify_on_reply_or_direct": (49, 4),
}


@dataclass(frozen=True)
class ReplayEvent:
    """A synthetic event joined to its saved with-history decision."""

    case_id: str
    label: str
    prediction: str
    direct_address: bool

    @property
    def notify_on_reply_or_direct(self) -> bool:
        return self.direct_address or self.prediction == "reply"

    @property
    def notify_also_on_look(self) -> bool:
        return self.notify_on_reply_or_direct or self.prediction == "look"


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path.name}: {exc}") from exc


def replay_dataset(dataset: str, cases: list, results: dict) -> tuple[ReplayEvent, ...]:
    """Pair every case with exactly one valid decision, in case order."""
    if not isinstance(cases, list) or not cases:
        raise ValueError(f"{dataset}: expected a non-empty list of cases")
    if not isinstance(results, dict):
        raise ValueError("expected an object containing saved results")
    prefix = f"{MODEL}|{dataset}|history|"
    events = []
    seen = set()
    for case in cases:
        case_id = case.get("id") if isinstance(case, dict) else None
        if not isinstance(case_id, str) or not case_id or "|" in case_id:
            raise ValueError(f"{dataset}: invalid case ID {case_id!r}")
        if case_id in seen:
            raise ValueError(f"{dataset}: duplicate case ID {case_id!r}")
        seen.add(case_id)
        label = case.get("label")
        if label not in ACTIONS:
            raise ValueError(f"{dataset}/{case_id}: invalid reference label {label!r}")

        event = case.get("event")
        if not isinstance(event, dict) or "reply_to" not in event:
            raise ValueError(f"{dataset}/{case_id}: missing structured reply target")
        reply_to = event["reply_to"]
        mentions = event.get("mentions")
        if reply_to is not None and not isinstance(reply_to, str):
            raise ValueError(f"{dataset}/{case_id}: invalid structured reply target")
        if not isinstance(mentions, list) or not all(isinstance(name, str) for name in mentions):
            raise ValueError(f"{dataset}/{case_id}: invalid structured mentions")

        key = prefix + case_id
        if key not in results:
            raise ValueError(f"{dataset}/{case_id}: missing saved prediction")
        result = results[key]
        prediction = result.get("prediction") if isinstance(result, dict) else None
        if prediction not in ACTIONS:
            raise ValueError(f"{dataset}/{case_id}: invalid saved prediction {prediction!r}")
        direct_address = reply_to == "Мила" or "Мила" in mentions
        events.append(ReplayEvent(case_id, label, prediction, direct_address))

    for key in results:
        if not isinstance(key, str):
            raise ValueError(f"{dataset}: invalid result key {key!r}")
        if key.startswith(prefix) and key[len(prefix):] not in seen:
            raise ValueError(f"{dataset}: prediction for unknown case {key[len(prefix):]!r}")
    return tuple(events)


def summarize(events: tuple[ReplayEvent, ...]) -> dict[str, int]:
    """Compute each reported count from the paired events."""
    return {
        "events": len(events),
        "gold_reply": sum(event.label == "reply" for event in events),
        "true_reply": sum(event.label == event.prediction == "reply" for event in events),
        "false_reply": sum(event.label != "reply" and event.prediction == "reply" for event in events),
        "look": sum(event.prediction == "look" for event in events),
        "look_on_ignore": sum(event.label == "ignore" and event.prediction == "look" for event in events),
        "direct_address": sum(event.direct_address for event in events),
        "notify_also_on_look": sum(event.notify_also_on_look for event in events),
        "notify_on_reply_or_direct": sum(event.notify_on_reply_or_direct for event in events),
    }


def _load_saved_results() -> dict:
    document = _read_json(HERE / "top_models_results.json")
    if not isinstance(document, dict) or "results" not in document:
        raise ValueError("top_models_results.json: missing results")
    return document["results"]


def _load_saved_dataset(dataset: str, results: dict) -> tuple[ReplayEvent, ...]:
    if dataset not in DATASETS:
        raise ValueError(f"unknown dataset {dataset!r}")
    return replay_dataset(dataset, _read_json(HERE / DATASETS[dataset]), results)


def load_saved_events(dataset: str) -> tuple[ReplayEvent, ...]:
    """Load the selected synthetic dataset with its saved Liquid decisions."""
    return _load_saved_dataset(dataset, _load_saved_results())


def main() -> int:
    """Print the observed counts and fail if the report cannot be reproduced."""
    try:
        results = _load_saved_results()
        counts = {
            dataset: summarize(_load_saved_dataset(dataset, results))
            for dataset in DATASETS
        }
    except ValueError as exc:
        print(f"Replay failed: {exc}", file=sys.stderr)
        return 1

    print(f"{MODEL} with history")
    print(f"{'metric':<27} {'main':>5} {'low':>5}")
    mismatches = []
    for metric, expected in BASELINE.items():
        main_count, low_count = counts["main"][metric], counts["low"][metric]
        print(f"{metric:<27} {main_count:>5} {low_count:>5}")
        for dataset, observed, target in zip(DATASETS, (main_count, low_count), expected, strict=True):
            if observed != target:
                mismatches.append(f"{dataset}/{metric}: expected {target}, got {observed}")
    for mismatch in mismatches:
        print(f"Baseline mismatch: {mismatch}", file=sys.stderr)
    return int(bool(mismatches))


if __name__ == "__main__":
    raise SystemExit(main())
