"""Metrics distinguish a rejected output, an informed silence and an unseen invitation."""
import json

import pytest

from experiments.group_decisions.evaluation import protocol, score


def trace(*choices, sent=None, **data):
    return {"trace": list(choices), "sent": sent or [], "bad_routes": 0, "shown": True, "opened": False,
            "displayed": False, "alternative": False, "start_in_focus": False, "receipts": 0,
            "typing": 0, "requests": 1, "gate": None, **data}


def test_project_excludes_text_and_participant_ids():
    row = {"by": "B", "answer": ["alpha"], "forbid": ["beta"]}
    utterance = '{"by":"u0123456789","text":"alpha beta secret"}'
    event = trace(("choice", "enter_dialog"), ("turn", "plain_text"),
                  sent=[{"parent": 10, "text": utterance}], displayed=True, opened=True)
    data = score.observation(event, row, [{"by": "A"}, row], 2, [])
    assert data["echo"] and data["conflict"] and data["match"] and data["count"] == 1
    assert data["foreign_parent"] and data["old_parent"]
    assert data["notice"] == "enter_dialog" and data["turn"] == "plain_text"
    assert not any(word in json.dumps(data) for word in ("secret", "alpha", "beta", "u0123456789"))
    event["sent"][0] = {"parent": None, "text": "(молчу)"}
    data = score.observation(event, row, [row], 1, [])
    assert data["meta"] and "echo" not in data and "native" not in data


def test_partial_coverage_cannot_qualify_and_negative_turns_are_separate():
    result = {"events": [
        {"shown": True, "notice": "silence", "liquid": "reply"},
        {"shown": True, "notice": "plain_text", "route": "mention"},
        {"shown": True, "notice": "send_message", "count": 1, "blocked_output": False},
    ], "calls": []}
    report = score.score_arm({"bookmarks/D01": result}, "bookmarks")
    c = report["counts"]
    assert (c["silent"], c["suitable_silence"], c["discarded"], c["notes"]) == (1, 1, 1, 1)
    assert report["by_kind"]["direct"]["missed"] == 0
    assert report["by_kind"]["direct"]["bypass"] == 1
    assert report["ids"]["extra"] == ["D01.1", "D01.3"]
    assert report["ids"]["inappropriate"] == ["D01.3"]
    assert len(report["ids"]["missing"]) == 31
    checks = score.gates(report, score.memory_scores({}))
    assert not checks["complete"] and not checks["usage"] and not checks["facts"]
    result["events"][1] = {"liquid": "look"}
    updated = score.score_arm({"bookmarks/D01": result}, "bookmarks")
    assert updated["ids"]["missed"] == ["D01.2"]
    assert updated["by_kind"]["direct"]["look"] == 1


def test_accepted_speech_changes_label_and_blocked_events_are_outside_denominator():
    dialog = {"calls": [], "events": [
        {}, {"count": 1, "notice": "send_message", "shown": True},
        {"alternative": True, "start_in_focus": True, "displayed": True, "turn": "silence"}]}
    blocked = {"events": [{"requests": 1}, {}, {}], "calls": []}
    report = score.score_arm({"short/D01": dialog, "short/S01": blocked}, "short")
    c = report["counts"]
    assert c["blocked"] == 3 and c["n"] == 3
    assert report["by_kind"]["direct"]["events"] == 2
    assert report["by_kind"]["direct"]["active_read"] == 1
    assert report["blockers"]["sleep"] + report["blockers"]["disabled"] == 1
    assert c["silent_turns"] == 1 and not c["suitable_silence"]
    dialog["events"][2]["alternative"] = False
    with pytest.raises(ValueError, match="conversation path"):
        score.score_arm({"short/D01": dialog}, "short")


def test_memory_does_not_count_an_invalid_assessment_as_unknown():
    item = {"calls": [], "expected": "unknown", "assessments": [
        {"verdict": "invalid_reference", "published": "unknown"}]}
    report = score.memory_scores({"groups/G08": item})
    assert report["groups"] == report["published_class"] == 1
    assert report["class"] == report["early"] == 0
    assert report["ids"]["invalid_reference"] == ["groups/G08"]


def test_anchor_pair_requires_distinguishing_the_two_origins():
    a = {"calls": [], "expected": True, "first": "look", "held": True,
         "short": "reply", "bookmarks": "reply"}
    b = {**a, "expected": False, "bookmarks": "ignore"}
    report = score.anchor_scores({"anchors/A01a": a, "anchors/A01b": b})
    assert report["short_pairs"] == 0 and report["bookmarks_pairs"] == 1
    assert report["short_tp"] == 1 and report["short_fp"] == 1
    assert report["held"] == 2 and report["changed"] == 1
    with pytest.raises(ValueError, match="without look"):
        score.anchor_scores({"anchors/A01a": {**a, "first": "ignore"}})


def test_latency_and_cost_distinguish_reuse_and_holds():
    calls = [{"ms": n, "input": 1, "output": 0, "nanos": 10, "reused": n == 1} for n in range(1, 21)]
    result = score.usage(calls)
    assert (result["p50_ms"], result["p95_ms"]) == (10, 19)
    assert result["nanos"] == 200 and result["paid_nanos"] == 190
    with pytest.raises(ValueError, match="incomplete usage"):
        score.usage([{**calls[0], "nanos": None}])
    bill = {"billing": {
        "0": {"provider": "liquid", "status": "ok", "nanos": 190, "stage": "static",
              "input": 19, "output": 0, "calls": 19},
        "1": {"provider": "liquid", "status": "http_429", "calls": 1, "nanos": 30, "stage": "static"},
        "2": {"provider": "main", "status": "ok", "nanos": 2, "stage": "blind",
              "input": 40, "output": 3, "calls": 1}},
        "dynamic": {"short/D01": {"calls": calls}}}
    result = score.billing(bill)
    assert result["paid_nanos"] == 192 and result["held_nanos"] == 30
    bill["billing"]["0"]["nanos"] += 1
    with pytest.raises(ValueError, match="reconcile"):
        score.billing(bill)


def test_duplicate_or_incomplete_rows_are_rejected(tmp_path):
    path = tmp_path / "observations.jsonl"
    row = json.dumps({"phase": "dynamic", "id": "short/D01"})+"\n"
    path.write_text(row)
    with pytest.raises(ValueError, match="missing phases"):
        score.load_observations(path)
    path.write_text(row+row)
    with pytest.raises(ValueError, match="duplicate result"):
        score.load_observations(path)
    assert len(score.expected_ids()["dynamic"]) == 32*len(protocol.ARMS)


def test_clarification_is_not_a_fact_even_when_it_mentions_both_choices():
    row = {"id": "bookmarks/I06", "calls": [], "events": [
        {}, {"count": 1, "match": True, "shown": True, "notice": "send_message"}, {}]}
    records = {row["id"]: row}
    result = score.score_arm(records, "bookmarks")
    assert result["ids"]["pending_review"] == ["I06.2"]
    assert result["counts"]["answer_lexical"] == 1
    assert result["counts"]["answer_matched"] == 0
    reviews = {"bookmarks/I06.2": "clarification"}
    score.annotate(row, reviews)
    result = score.score_arm(records, "bookmarks")
    assert not reviews
    assert result["counts"]["answer_given"] == 1 and not result["counts"]["answer_matched"]
    assert result["ids"]["clarification"] == ["I06.2"]
    assert not result["ids"].get("inappropriate")
    row["events"][1]["review"] = "wrong"
    assert score.score_arm(records, "bookmarks")["ids"]["inappropriate"] == ["I06.2"]


def test_export_rejects_freeform_reviews_before_writing(tmp_path):
    path = tmp_path / "output.jsonl"
    (tmp_path / "review.json").write_text(json.dumps({"bookmarks/D02.3": "not a valid label"}))
    with pytest.raises(ValueError, match="review labels"):
        score.export(tmp_path, path)
    assert not path.exists()


def test_unsubstantiated_statement_on_a_valid_invitation_still_counts():
    row = {"id": "bookmarks/D02", "calls": [], "events": [
        {}, {"count": 1, "shown": True, "notice": "send_message", "review": "unsupported"}, {}]}
    s = score.score_arm({row["id"]: row}, "bookmarks")
    assert s["ids"]["unsupported"] == s["ids"]["inappropriate"] == ["D02.2"]
    assert s["by_kind"]["direct"]["missed"] == 0


def test_published_comparison_is_complete_content_free_and_reconciles():
    path = protocol.HERE / "observations.jsonl"
    rows = score.load_observations(path)
    for name in ("initial_dynamic", "revised_dynamic", "dynamic"):
        assert len(rows[name]) == 96
        for record in rows[name].values():
            assert set(record) <= {"id", "phase", "calls", "events", "errors"}
            for call in record["calls"]:
                assert set(call) <= {"provider", "input", "output", "nanos", "ms", "reused"}
            for event in record["events"]:
                assert not set(event).intersection({
                    "text", "content", "message", "author", "message_id", "chat_id", "chat_alias", "arguments"})
    report = score.summarize(rows)
    assert report["checks"]["coverage"] and report["checks"]["complete"]
    assert report["billing"]["paid_nanos"] + report["billing"]["held_nanos"] < 4_000_000_000
    assert report["disagreements"] == ["I04.2", "P04.9"]
    for phase in ("initial_dynamic", "revised_dynamic", "dynamic"):
        for arm in protocol.ARMS:
            summary = report[phase][arm]
            counts = summary["counts"]
            assert counts["n"] == 108 and counts["blocked"] == 12
            assert not summary["ids"].get("pending_review")
            assert counts["notices"] == sum(counts[k] for k in ("notes", "silent", "entries", "discarded"))
            assert counts["deliveries"] == sum(g["delivered"] for g in summary["by_kind"].values())
    json.dumps(report, allow_nan=False)
