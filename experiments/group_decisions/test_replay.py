"""Offline regression tests for replay of the saved group decisions."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import replay


MODEL = "liquid/d1.3-ultra"


def make_case(case_id, *, label="ignore", reply_to=None, mentions=()):
    return {
        "id": case_id,
        "label": label,
        "event": {"text": "alpha message", "reply_to": reply_to, "mentions": list(mentions)},
    }


class ReplayTests(unittest.TestCase):
    def test_notification_policies_use_structured_addresses_and_case_order(self):
        cases = [
            make_case("b", mentions=("Мила",)),
            make_case("a", reply_to="Мила"),
            make_case("c", label="reply", reply_to="Мила", mentions=("Мила",)),
            make_case("e"),
            make_case("d"),
        ]
        cases[-1]["event"]["text"] = "Мила, alpha question?"
        cases[-1]["direct_request"] = True
        results = {
            f"{MODEL}|main|history|{case_id}": {"prediction": action}
            for case_id, action in (
                ("d", "ignore"), ("e", "look"), ("c", "reply"), ("a", "look"), ("b", "ignore")
            )
        }
        results.update({
            f"{MODEL}|low|history|b": {"prediction": "reply"},
            f"{MODEL}|main|event|b": {"prediction": "reply"},
            "other/model|main|history|b": {"prediction": "reply"},
        })

        events = replay.replay_dataset("main", cases, results)
        self.assertEqual(
            [
                (event.case_id, event.prediction, event.direct_address,
                 event.notify_also_on_look, event.notify_on_reply_or_direct)
                for event in events
            ],
            [
                ("b", "ignore", True, True, True),
                ("a", "look", True, True, True),
                ("c", "reply", True, True, True),
                ("e", "look", False, True, False),
                ("d", "ignore", False, False, False),
            ],
        )
        counts = replay.summarize(events)
        self.assertEqual(counts["notify_also_on_look"], 4)
        self.assertEqual(counts["notify_on_reply_or_direct"], 3)

    def test_saved_counts_match_design_table(self):
        results = json.loads((replay.HERE / "top_models_results.json").read_text(
            encoding="utf-8"
        ))["results"]
        metrics = (
            "events", "gold_reply", "true_reply", "false_reply", "look",
            "look_on_ignore", "direct_address", "notify_also_on_look", "notify_on_reply_or_direct",
        )
        for dataset, filename, expected in (
            ("main", "cases.json", (120, 48, 48, 1, 44, 18, 28, 93, 49)),
            ("low", "low_activity.json", (60, 4, 4, 0, 36, 30, 3, 40, 4)),
        ):
            with self.subTest(dataset=dataset):
                cases = json.loads((replay.HERE / filename).read_text(encoding="utf-8"))
                counts = replay.summarize(replay.replay_dataset(dataset, cases, results))
                self.assertEqual(tuple(counts[metric] for metric in metrics), expected)

    def test_incomplete_or_invalid_pairs_are_rejected(self):
        case = make_case("alpha")
        key = f"{MODEL}|main|history|alpha"
        valid = {key: {"prediction": "ignore"}}
        cases = (
            ([case, case], valid, "duplicate case ID"),
            ([case], {}, "missing saved prediction"),
            ([case], {key: {"prediction": "unknown"}}, "invalid saved prediction"),
            ([case], {**valid, key + "-extra": {"prediction": "ignore"}}, "unknown case"),
            ([make_case("alpha", label="unknown")], valid, "invalid reference label"),
            ([{"id": "alpha", "label": "ignore", "event": {"mentions": []}}], valid,
             "missing structured reply target"),
        )
        for events, results, error in cases:
            with self.subTest(error=error):
                with self.assertRaisesRegex(ValueError, error):
                    replay.replay_dataset("main", events, results)

    def test_duplicate_keys_cannot_silently_replace_a_prediction(self):
        document = (
            '{"results": {'
            f'"{MODEL}|main|history|alpha": {{"prediction": "ignore"}},'
            f'"{MODEL}|main|history|alpha": {{"prediction": "reply"}}'
            '}}'
        )
        stderr = io.StringIO()
        with patch.object(replay.Path, "read_text", return_value=document), redirect_stderr(stderr):
            self.assertEqual(replay.main(), 1)
        self.assertIn("duplicate JSON key", stderr.getvalue())

    def test_valid_but_changed_inputs_fail_baseline_verification(self):
        case = make_case("alpha")
        results = {"results": {
            f"{MODEL}|{dataset}|history|alpha": {"prediction": "ignore"}
            for dataset in ("main", "low")
        }}
        stderr = io.StringIO()
        documents = [json.dumps(results), json.dumps([case]), json.dumps([case])]
        with patch.object(replay.Path, "read_text", side_effect=documents):
            with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                self.assertEqual(replay.main(), 1)
        self.assertIn("main/events: expected 120, got 1", stderr.getvalue())
        self.assertIn("low/events: expected 60, got 1", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
