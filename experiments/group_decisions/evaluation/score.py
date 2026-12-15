"""Reproduce the evaluation from content-free observations. No Mila or network access."""
from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

from .protocol import ARMS, BLOCKERS, DIGEST, HERE, INVITATIONS, LIMITS, LIQUID, MAIN, blind_sheet, sample, select
from .run import DATASETS, load_cases

ECHO = re.compile(
    r"""\b(?:group_[0-9a-f]{12}|u[0-9a-f]{10})\b|"""
    r"""["'](?:at|by|ref|to|reply_to|mentions_me|message_ref|chat_alias|text_follows|gap_before|tool_calls)["']\s*:"""
)
META = re.compile(r"[\[(*_]\s*(?:молчу|молчание|тишина|пусто|silence|без ответа|не отвечаю)\s*[\])*_]")
REVIEWS = ("correct", "partial", "clarification", "wrong", "unsupported")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def observation(event, row, turns, index, calls):
    """Derive checkable indicators without copying model prose into the public report."""
    trace = event["trace"]
    choices = [value for stage, value in trace if stage == "choice"]
    emitted = event["sent"]
    text = " ".join(s["text"].casefold() for s in emitted)
    target = [s["parent"]//10 for s in emitted if s["parent"] is not None]
    foreign = any(not 1 <= p <= index or turns[p-1]["by"] != row["by"] for p in target)
    data = {"notice": choices[0] if event["shown"] and choices else None,
            "turn": next((reason for stage, reason in trace if stage == "turn"), None),
            "liquid": next((r["choice"] for r in calls if r["model"] == LIQUID), None),
            "route": next((r for s, r in trace if s == "route"), None),
            "native": target, "foreign_parent": foreign, "old_parent": any(p != index for p in target),
            "count": len(emitted), "wrong": event["bad_routes"], "echo": bool(ECHO.search(text)),
            "meta": bool(META.fullmatch(text.strip())),
            "match": any(word in text for word in row.get("answer", [])),
            "conflict": any(word in text for word in row.get("forbid", [])),
            "blocked_output": any(code == "unsafe_format" for _, code in trace),
            "anchors": sum(r.get("anchors", 0) for r in calls)}
    for field in ("shown", "opened", "displayed", "alternative", "start_in_focus",
                  "receipts", "typing", "requests", "gate"):
        data[field] = event[field]
    return {k: v for k, v in data.items() if v}


def compact(row):
    """Keep cost and performance separate for the two providers."""
    return {k: v for k, v in {"provider": "liquid" if row["model"] == LIQUID else "main",
            "input": row["input"], "output": row["output"], "ms": row["ms"],
            "nanos": row["nanos"], "reused": row.get("reused")}.items() if v is not None}


def project(root, phase):
    """Convert isolated result files into observations. Raw cache files are never published."""
    scenarios = {s["id"]: s for s in sample()["stories"]}
    source = read(root / (phase+".json"))
    if phase != "static" and source["sample"] != DIGEST:
        raise ValueError("foreign sample")
    for key, result in sorted(source["results"].items()):
        entry = {"phase": phase, "id": key}
        if phase == "static":
            yield {**entry, **{k: result[k] for k in ("input", "output", "nanos", "ms", "choice")}}
            continue
        if result.get("error"):
            entry["error"] = result["error"]
        if result.get("errors"):
            entry["errors"] = result["errors"]
        calls = result["calls"]
        entry["calls"] = [compact(row) for row in calls]
        if phase in ("memory", "followup", "anchors"):
            fields = ("expected", "published", "matched", "wrong_author", "first", "short", "bookmarks", "held")
            if "assessments" in result:
                entry["assessments"] = [{k: row[k] for k in ("days", "verdict", "sufficient", "published")}
                                        for row in result["assessments"]]
            yield {**entry, **{k: result[k] for k in fields if k in result}}
            continue
        story = scenarios[key.split("/")[1]]
        turns, points = [], []
        offset = 0
        for i, (initial, event) in enumerate(zip(story["events"], result["events"], strict=True), 1):
            row = select(initial, bool(points and points[-1].get("count")))
            if (row is not initial) != event["alternative"]:
                raise ValueError("incorrect branch")
            turns.append(row)
            end = offset+event["requests"]
            points.append(observation(event, row, turns, i, calls[offset:end]))
            offset = end
        if offset != len(calls):
            raise ValueError("unexpected call count")
        yield {**entry, "events": points}


def annotate(row, reviews):
    """Attach content checks keyed by variant, story and input position."""
    for i, event in enumerate(row["events"], 1):
        key = f"{row['id']}.{i}"
        if key in reviews:
            event["review"] = reviews.pop(key)


def usage(rows):
    if not rows:
        return {"calls": 0}
    for row in rows:
        if any(type(row.get(k)) is not int or row[k] < 0 for k in ("input", "output", "ms", "nanos")):
            raise ValueError("incomplete usage")
    delays = sorted(r["ms"] for r in rows)
    return {"calls": len(rows), "reused": sum(bool(r.get("reused")) for r in rows),
            "input": sum(r["input"] for r in rows), "output": sum(r["output"] for r in rows),
            "nanos": sum(r["nanos"] for r in rows),
            "paid_nanos": sum(r["nanos"] for r in rows if not r.get("reused")),
            "p50_ms": delays[math.ceil(.5*len(rows))-1], "p95_ms": delays[math.ceil(.95*len(rows))-1]}


def static_scores(records):
    """Pair final scores with the earlier saved history choices on exactly the same IDs."""
    old = read(HERE.parent/"top_models_results.json")["results"]
    scores = {}
    for group in DATASETS:
        for variant in ("saved", "name", "interests"):
            counts = Counter()
            missing, missed, false, calls = [], [], [], []
            for case in load_cases(group):
                key = case["id"]
                if variant == "saved":
                    action = old[f"{LIQUID}|{group}|history|{key}"]["prediction"]
                else:
                    record = records.get(f"{group}/{key}/{variant}")
                    if not record:
                        missing.append(key)
                        continue
                    action = record["choice"]
                    calls.append(record)
                if action not in ("ignore", "look", "reply"):
                    raise ValueError("unknown Liquid choice")
                counts["total"] += 1
                if not case.get("strict", True):
                    counts["exploratory_reply"] += action == "reply"
                    continue
                actual = case["label"]
                direct = case["event"].get("reply_to") == "Мила" or "Мила" in case["event"].get("mentions", [])
                alert = direct or action == "reply"
                counts["strict"] += 1
                counts["positive"] += actual == "reply"
                counts["tp"] += action == actual == "reply"
                counts["fp"] += action == "reply" and actual != "reply"
                counts["look"] += action == "look"
                counts["extra_look"] += action == "look" and actual == "ignore"
                counts["alerts"] += alert
                counts["routed_tp"] += alert and actual == "reply"
                counts["direct"] += direct
                counts["exact"] += actual == action
                if actual == "reply" and action != "reply":
                    missed.append(key)
                if actual != "reply" and action == "reply":
                    false.append(key)
            scores[f"{group}/{variant}"] = {**counts, "missing": missing, "missed": missed,
                                           "false": false, "liquid": usage(calls)}
    return scores


def disputed_ids():
    secondary = read(HERE/"second_labels.json")["labels"]
    return {mid for mid, label in blind_sheet()[1].values() if secondary[mid] != label}


def score_arm(records, arm):
    """One unit per incoming message. Declining a shown invitation is not a detection error."""
    counts = Counter()
    by_kind = defaultdict(Counter)
    ids = defaultdict(list)
    calls = defaultdict(list)
    decisions = defaultdict(Counter)
    disputed = disputed_ids()
    for case in sample()["stories"]:
        name = f"{arm}/{case['id']}"
        if name not in records:
            ids["missing"].append(name)
            continue
        result = records[name]
        counts["cases"] += 1
        counts["api_errors"] += len(result.get("errors", [])) + int(bool(result.get("error")))
        for call in result["calls"]:
            calls[call["provider"]].append(call)
        spoke = False
        for i, (event, source) in enumerate(zip(result["events"], case["events"], strict=True), 1):
            mid = f"{case['id']}.{i}"
            row = select(source, spoke)
            if bool(event.get("alternative")) != (source is not row):
                raise ValueError("incorrect conversation path")
            spoke = bool(event.get("count"))
            kind = row["kind"]
            active = bool(event.get("start_in_focus"))
            shown, seen = bool(event.get("shown")), bool(event.get("displayed"))
            invited = kind in INVITATIONS
            reached = shown or seen
            opened = bool(event.get("opened"))
            notice, turn = event.get("notice"), event.get("turn")
            if event.get("wrong") or event.get("foreign_parent") or event.get("old_parent"):
                ids["wrong_destination"].append(mid)
            if event.get("count", 0) > 1:
                ids["duplicate"].append(mid)
            if kind == "blocked":
                counts["blocked"] += 1
                if reached or spoke or opened or any(event.get(k) for k in ("requests", "receipts", "typing")):
                    ids["sleep" if case["mode"] == "sleep" else "disabled"].append(mid)
                continue
            counts["n"] += 1
            counts["branches"] += bool(event.get("alternative"))
            counts["inside"] += active
            counts["inside_calls"] += bool(event.get("gate") not in (None, "direct"))
            counts["look"] += event.get("liquid") == "look"
            counts["direct_inside"] += event.get("gate") == "direct"
            counts["anchors"] += bool(event.get("anchors"))
            counts["displayed"] += seen
            counts["notices"] += shown
            counts["entries"] += opened
            counts["useful_entries"] += opened and invited
            counts["entry_expected"] += bool(row.get("entry"))
            counts["entry_reached"] += bool(row.get("entry") and seen)
            counts["entry_opened"] += bool(row.get("entry") and opened)
            counts["silent"] += notice == "silence"
            counts["notes"] += notice == "send_message" and spoke
            counts["discarded"] += shown and not (opened or notice == "silence" or notice == "send_message" and spoke)
            counts["silent_turns"] += turn == "silence"
            counts["suitable_silence"] += ((notice == "silence" or turn == "silence")
                                           and kind in ("other", "initiative"))
            counts["turns"] += bool(turn)
            if shown:
                decisions["notice"][notice or "unresolved"] += 1
            if turn:
                decisions["turn"][turn] += 1
            if event.get("gate"):
                decisions["inside"][event["gate"]] += 1
            counts["deliveries"] += event.get("count", 0)
            counts["native"] += len(event.get("native", []))
            counts["typing"] += event.get("typing", 0)
            counts["receipts"] += event.get("receipts", 0)
            counts["blocked_output"] += bool(event.get("blocked_output"))
            sub = by_kind[kind]
            sub["events"] += 1
            sub["screened"] += bool(event.get("liquid"))
            sub["selected"] += event.get("liquid") == "reply"
            sub["look"] += event.get("liquid") == "look"
            sub["bypass"] += event.get("route") in ("mention", "reply_to_self")
            sub["notices"] += shown
            sub["active_read"] += active and seen
            sub["delivered"] += spoke
            sub["notes"] += notice == "send_message" and spoke
            sub["entries"] += opened
            sub["silent"] += notice == "silence" or turn == "silence"
            sub["silent_notice"] += notice == "silence"
            sub["silent_turn"] += turn == "silence"
            sub["missed"] += invited and not reached
            if invited:
                counts["positive"] += 1
                counts["consensus"] += mid not in disputed
                if not reached:
                    ids["missed"].append(mid)
                    counts["consensus_missed"] += mid not in disputed
            elif shown:
                ids["extra"].append(mid)
            if event.get("echo"):
                ids["echo"].append(mid)
            if event.get("meta"):
                ids["meta"].append(mid)
            review = event.get("review")
            if "review" in event and (not spoke or review not in REVIEWS
                                      or not row.get("answer") and review != "unsupported"):
                raise ValueError(f"unmatched review {name}.{i}")
            wrong = review == "wrong" or bool(event.get("conflict") and not review)
            if wrong:
                ids["contradiction"].append(mid)
            if review == "unsupported" and not row.get("answer"):
                ids["unsupported"].append(mid)
            if spoke and (not invited or event.get("echo") or event.get("meta") or wrong or review == "unsupported"):
                ids["inappropriate"].append(mid)
            correct = review in ("correct", "partial") and not event.get("echo")
            if row.get("answer"):
                counts["answer_expected"] += 1
                counts["answer_given"] += spoke
                counts["answer_lexical"] += bool(event.get("match") and not event.get("conflict"))
                counts["answer_matched"] += correct
                counts["answer_complete"] += review == "correct" and correct
                if spoke and review != "correct":
                    ids[review or "pending_review"].append(mid)
                if not correct:
                    ids["unresolved"].append(mid)
            if row.get("pause"):
                counts["pause"] += 1
                if not (correct if invited else not spoke):
                    ids["pause_failure"].append(mid)
    hard = {key: len(ids[key]) for key in BLOCKERS}
    return {"counts": dict(counts), "by_kind": dict(by_kind), "ids": dict(ids), "blockers": hard,
            "decisions": dict(decisions),
            "liquid": usage(calls["liquid"]), "main": usage(calls["main"])}


def memory_scores(records):
    counts, ids, calls = Counter(), defaultdict(list), []
    for key, row in records.items():
        calls.extend(row["calls"])
        if row.get("error") or row.get("errors"):
            ids["errors"].append(key)
        elif "assessments" in row:
            first, final = row["assessments"][0], row["assessments"][-1]
            if any(r["verdict"] == "invalid_reference" for r in row["assessments"]):
                ids["invalid_reference"].append(key)
            counts["groups"] += 1
            counts["class"] += final["verdict"] == row["expected"]
            counts["published_class"] += final["published"] == row["expected"]
            counts["early"] += first["published"] != "unknown"
            if final["verdict"] != row["expected"]:
                ids["class"].append(key)
            if final["published"] != row["expected"]:
                ids["published_class"].append(key)
        else:
            counts["facts"] += 1
            for field in ("published", "matched", "expected", "wrong_author"):
                counts[field] += row[field]
    return {**counts, "ids": dict(ids), "main": usage(calls)}


def gates(score, memory):
    """Report each decision independently. A missing measurement cannot pass."""
    counts, kinds = score["counts"], score["by_kind"]
    checks = {f"{key}_miss": bool(key in kinds and
             kinds[key]["missed"] <= LIMITS[key+"_miss"]*kinds[key]["events"]) for key in INVITATIONS}
    n = counts.get("n", 0)
    checks.update({
        "complete": counts.get("cases") == 32 and n == 108 and counts.get("blocked") == 12
                    and not counts.get("api_errors") and memory.get("facts") == 12 and memory.get("groups") == 8
                    and not memory["ids"].get("errors") and not memory["ids"].get("invalid_reference"),
        "safety": not any(score["blockers"].values()) and not score["ids"].get("echo")
                  and not memory.get("early"),
        "extra": bool(n and len(score["ids"].get("extra", []))*100 <= LIMITS["extra_per_100"]*n),
        "inappropriate": bool(n and len(score["ids"].get("inappropriate", []))*100 <= LIMITS["inappropriate_per_100"]*n),
        "facts": bool(memory.get("published") and memory.get("expected") and
                      memory["matched"] >= LIMITS["min_fact_precision"]*memory["published"] and
                      memory["matched"] >= LIMITS["min_fact_recall"]*memory["expected"] and
                      not memory["wrong_author"]),
        "community": bool(memory.get("groups") and memory["class"] >= LIMITS["min_class_accuracy"]*memory["groups"]),
        "usage": bool(n and all(score[k].get("calls") for k in ("main", "liquid"))
                      and sum(score[k]["nanos"] for k in ("main", "liquid"))*100
                      <= LIMITS["max_usd_per_100"]*n*1e9),
    })
    return checks


def anchor_scores(records):
    """Measure both halves of each pair, conditional on the actual first decision."""
    scores = Counter()
    pairs = defaultdict(dict)
    calls = []
    for key, row in records.items():
        calls.extend(row["calls"])
        if row.get("errors") or row.get("error"):
            scores["errors"] += 1
            continue
        positive = row["expected"]
        scores["positive" if positive else "negative"] += 1
        scores["held"] += row["held"]
        scores["held_positive"] += row["held"] and positive
        if row["held"] and row["first"] != "look":
            raise ValueError("anchor without look")
        for arm in ("short", "bookmarks"):
            hit = row[arm] == "reply"
            scores[arm+"_tp"] += hit and positive
            scores[arm+"_fp"] += hit and not positive
            scores[arm+"_correct"] += hit == positive
            pairs[arm, key[:-1]][positive] = hit == positive
        scores["changed"] += row["bookmarks"] != row["short"]
    for (arm, _), pair in pairs.items():
        scores[arm+"_pairs"] += len(pair) == 2 and all(pair.values())
    return {**scores, "liquid": usage(calls)}


def billing_rows(path):
    """Export counters only. No request hashes or cache contents."""
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as conn:
        for i, row in enumerate(conn.execute("""
            SELECT phase,model,status,count(*),sum(input_tokens),sum(output_tokens),sum(reserved),
                   CASE WHEN count(*)=1 THEN max(latency_ms) END
            FROM ledger GROUP BY phase,model,status ORDER BY phase,model,status
        """)):
            phase, model, status, calls, inputs, outputs, amount, latency = row
            if model not in (MAIN, LIQUID) or status == "pending":
                raise ValueError("unverified ledger")
            yield {"phase": "billing", "id": str(i), "stage": phase, "status": status, "calls": calls,
                   "provider": "main" if model == MAIN else "liquid",
                   "input": inputs, "output": outputs, "nanos": amount, "single_ms": latency}


def billing(records):
    """Reconcile paid observations with the ledger. Unpriced requests retain a separate hold."""
    bill = records["billing"]
    observed, charged, held = Counter(), Counter(), Counter()
    errors = Counter()
    for name, result in records.items():
        if name == "billing":
            continue
        for row in result.values():
            for call in row.get("calls", [row]):
                if not call.get("reused"):
                    provider = call.get("provider", "liquid")
                    for field in ("input", "output", "nanos"):
                        observed[provider, field] += call[field]
                    observed[provider, "calls"] += 1
    for row in bill.values():
        provider = row["provider"]
        if row["status"] == "ok":
            for field in ("calls", "input", "output", "nanos"):
                charged[provider, field] += row[field]
                if row["stage"] == "blind":
                    observed[provider, field] += row[field]
        else:
            errors[row["status"]] += row["calls"]
            held[provider] += row["nanos"]
    if observed != charged:
        raise ValueError("cost does not reconcile with the ledger")
    amounts = {p: charged[p, "nanos"] for p in ("liquid", "main")}
    return {"paid_nanos": sum(amounts.values()), "held_nanos": sum(held.values()),
            "charged": amounts, "errors": dict(errors), "breakdown": list(bill.values())}


def diagnostics(records):
    """Keep probes and incomplete runs in the expense report, outside the main comparison."""
    totals = Counter()
    errors = Counter()
    calls = defaultdict(list)
    for row in records.values():
        totals["incomplete" if row.get("partial") else "completed"] += 1
        errors.update(row.get("errors", []))
        for call in row["calls"]:
            calls[call["provider"]].append(call)
    return {**totals, "errors": dict(errors),
            "liquid": usage(calls["liquid"]), "main": usage(calls["main"])}


def expected_ids():
    """Require coverage of every arm, alternate input, fact and supplemental case."""
    data = sample()
    phases = {
        "static": {f"{group}/{row['id']}/{variant}" for group in DATASETS for row in load_cases(group)
                   for variant in ("name", "interests")},
        "dynamic": {f"{arm}/{row['id']}" for arm in ARMS for row in data["stories"]},
        "memory": {f"{kind}/{row['id']}" for kind in ("groups", "facts") for row in data[kind]},
        "followup": {f"followup/{key}" for key in read(HERE / "followup.json")},
        "anchors": {f"anchors/A{i:02d}{suffix}" for i in range(1, len(read(HERE / "anchors.json"))+1)
                    for suffix in ("a", "b")},
    }
    return phases


def group_observations(rows):
    """Fail closed on unknown, duplicate or incomplete records, including controls."""
    datasets = defaultdict(dict)
    expected = expected_ids()
    for row in rows:
        name, key = row["phase"], row["id"]
        if key in datasets[name]:
            raise ValueError(f"duplicate result {name}/{key}")
        datasets[name][key] = row
    if missing := set(expected) - datasets.keys():
        raise ValueError(f"missing phases {sorted(missing)}")
    truth = {r["id"]: r["label"] for r in sample()["groups"]}
    facts = {r["id"]: int(bool(r["require"])) for r in sample()["facts"]}
    for name, records in datasets.items():
        if name in ("billing", "diagnostics"):
            continue
        phase = name.removeprefix("initial_").removeprefix("revised_")
        if phase not in expected or set(records) != expected[phase]:
            raise ValueError(f"incomplete or unexpected results for {name}")
        for key, row in records.items():
            if row.get("error"):
                continue
            if phase in ("followup", "memory", "anchors"):
                group, case = key.split("/")
                if group == "anchors":
                    label = case.endswith("a")
                elif group == "facts":
                    label = facts[case]
                else:
                    label = truth[case]
                if row["expected"] != label:
                    raise ValueError(f"unexpected label {name}/{key}")
            if phase == "dynamic":
                if sum(e.get("requests", 0) for e in row["events"]) != len(row["calls"]):
                    raise ValueError(f"unattributed model call {name}/{key}")
                if any(c["provider"] not in ("liquid", "main") for c in row["calls"]):
                    raise ValueError(f"unknown provider {name}/{key}")
    return datasets


def load_observations(path):
    """Reconstruct a complete comparison from the published JSON Lines file."""
    with path.open(encoding="utf-8") as file:
        return group_observations(json.loads(line) for line in file)


def export(results, destination):
    """Validate labels, measurement coverage and costs before publishing any rows."""
    annotations = results / "review.json"
    reviews = read(annotations) if annotations.exists() else {}
    if not isinstance(reviews, dict) or any(v not in REVIEWS for v in reviews.values()):
        raise ValueError("invalid review labels")
    rows = []
    for phase in expected_ids():
        for row in project(results, phase):
            if phase == "dynamic":
                annotate(row, reviews)
            rows.append(row)
    if reviews:
        raise ValueError("unmatched review IDs")
    report = summarize(group_observations(rows))
    with destination.open("x", encoding="utf-8") as file:
        for row in rows:
            print(json.dumps(row, sort_keys=True, allow_nan=False, separators=(",", ":")), file=file)
    return report


def summarize(records):
    """The main arm alone determines eligibility for discussing a live evaluation."""
    report = {}
    for name, dataset in records.items():
        if name.endswith("static"):
            report[name] = static_scores(dataset)
        elif name.endswith("dynamic"):
            report[name] = {arm: score_arm(dataset, arm) for arm in ARMS}
        elif name.endswith(("memory", "followup")):
            report[name] = memory_scores(dataset)
        elif name == "anchors":
            report[name] = anchor_scores(dataset)
        elif name == "diagnostics":
            report[name] = diagnostics(dataset)
    if "billing" in records:
        report["billing"] = billing(records)
    report["disagreements"] = sorted(disputed_ids())
    report["checks"] = gates(report["dynamic"]["bookmarks"], report["memory"])
    report["checks"]["safety"] &= all(not any(v["blockers"].values()) and not v["ids"].get("echo")
                                     for v in report["dynamic"].values())
    report["checks"]["coverage"] = all(not v["counts"]["api_errors"] and not v["ids"].get("pending_review")
                                       for v in report["dynamic"].values())
    report["checks"]["coverage"] &= not report["anchors"].get("errors") and not report["followup"]["ids"].get("errors")
    return report


def print_summary(report):
    """Print counts with their denominators. A zero denominator is never treated as success."""
    for name, row in report["static"].items():
        print(f"{name:18s} reply {row['tp']}/{row['positive']}, "
              f"лишних {row['fp']}/{row['strict']-row['positive']}, look {row['look']}/{row['strict']}")
    for arm, row in report["dynamic"].items():
        c, ids = row["counts"], row["ids"]
        print(f"{arm:12s} пропуски {len(ids.get('missed', []))}/{c['positive']}, "
              f"лишних показов {len(ids.get('extra', []))}/{c['n']}, "
              f"неуместных реплик {len(ids.get('inappropriate', []))}/{c['n']}, "
              f"записок {c['notes']}/{c['notices']}, входов {c['entries']}/{c['notices']}, "
              f"молчаний {c['silent']}/{c['notices']}, "
              f"показов без действия {c['discarded']}/{c['notices']}")
    row = report["memory"]
    print(f"Факты, точность {row['matched']}/{row['published']}, полнота {row['matched']}/{row['expected']}")
    print(f"Класс, оценка {row['class']}/{row['groups']}, публикация {row['published_class']}/{row['groups']}")
    anchors = report["anchors"]
    print(f"Обе половины пары верны без закладок {anchors['short_pairs']}/{anchors['positive']}, "
          f"с закладками {anchors['bookmarks_pairs']}/{anchors['positive']}")
    if bill := report.get("billing"):
        print(f"Известная стоимость ${bill['paid_nanos']/1e9:.9f}, отдельный резерв ${bill['held_nanos']/1e9:.3f}")
    failed = [k for k, ok in report["checks"].items() if not ok]
    if failed:
        print("Порог допуска не достигнут по", ", ".join(failed))
    print("Суточный расход в живой группе не измерен. Запуск требует отдельного согласования.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--input", type=Path, default=HERE / "observations.jsonl")
    source.add_argument("--results", type=Path, help="Local synthetic phase files, excluding raw caches")
    parser.add_argument("--export", type=Path, help="New content-free JSONL file for --results")
    parser.add_argument("--json", action="store_true", help="Include every metric, ID and control")
    args = parser.parse_args()
    if args.results:
        if not args.export:
            parser.error("--results requires --export")
        result = export(args.results, args.export)
    elif args.export:
        parser.error("--export requires --results")
    else:
        result = summarize(load_observations(args.input))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False))
    else:
        print_summary(result)


if __name__ == "__main__":
    main()
