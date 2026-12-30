"""Regression tests for the V6.2.2 scoring and delivery boundaries."""

import json
from unittest import TestCase
from unittest.mock import patch

import test_v621 as fixtures
from test_v621 import F, G, H, check
from test_inline import DIFF
from verification.engine import Engine

DRIFT = dict(F, root="bad-call-on-invalid-input")
REQUIRED = dict(
    F,
    verification="python",
    verification_required=True,
    arguments=json.dumps(dict(op="arity", symbol="f", line=3, basis="signature")),
)


class Consistency(TestCase):
    setUp = fixtures.Regression.setUp
    send = fixtures.Regression.send

    def test_mixed_score_is_order_independent(self):
        low = dict(F, value="low")
        for fs in ([low, H], [H, low]):
            self.send("review fresh", fs, ["N1", "N2"])
            self.assertIsNone(self.report["points"])
            self.assertEqual(self.report["rows"][1]["value"], "unknown")

    def test_surviving_reference(self):
        self.send("review", [dict(F, value="low"), H], ["N2"])
        self.assertEqual(self.report["rows"][1]["refs"], ["R1-1"])
        self.assertEqual(self.report["points"], 83)
        self.assertEqual(self.sent, [4])

    def repeat(self, cmd):
        self.send("review", [F], ["N1"], partial=True)
        follow = [] if cmd == "review fresh" else [check("R1-1", "open")]
        self.send(cmd, [DRIFT], ["N1"], follow=follow)
        self.assertEqual(self.sent, [3])
        self.assertEqual(list(self.history["open"]), ["R1-1"])
        self.assertEqual(self.report["rows"][1]["refs"], ["R1-1"])

    def test_repeat_partial(self):
        for cmd in ("review fresh", "review", "recheck"):
            with self.subTest(cmd=cmd):
                # Each command starts from the same partial baseline in its own DB.
                if cmd != "review fresh":
                    fixtures.Regression.new_review(self)
                self.repeat(cmd)

    def test_legacy_text(self):
        self.send("review", [F], ["N1"])
        self.history.pop("signatures", None)
        with self.t.db:
            self.t.db.execute(
                "UPDATE tasks SET review_json=?", (json.dumps(self.history),)
            )
        self.send("review fresh", [DRIFT], ["N1"])
        self.assertEqual(self.sent, [3])

    def test_different_evidence_same_location(self):
        self.send("review", [F], ["N1"])
        self.send("review fresh", [G], ["N1"])
        self.assertEqual(self.sent, [3, 3])

    def test_changed_trigger_same_line(self):
        self.send("review", [F], ["N1"])
        self.send("review fresh", [dict(DRIFT, trigger="different input")], ["N1"])
        self.assertEqual(self.sent, [3, 3])

    def test_moved_unique_hunk(self):
        self.send("review", [F], ["N1"])
        self.r.changes = lambda n: (
            [dict(path="kernel.py", diff=DIFF.replace("+2,3", "+5,3"))],
            0,
        )
        self.send("review fresh", [dict(DRIFT, line=6)], ["N1"])
        self.assertEqual(self.sent, [3])
        self.assertEqual(self.history["anchors"]["R1-1"][1], 6)

    def test_required_missing(self):
        self.t.opts["independent_verification"] = False
        self.send("review", [REQUIRED], ["N1"])
        self.assertFalse(self.sent)
        self.assertIsNone(self.report["points"])

    def test_required_error(self):
        with patch.object(Engine, "run", return_value=dict(result="error")):
            self.send("review", [REQUIRED], ["N1"], [check("N1", "open")])
        self.assertFalse(self.sent)
        self.assertIsNone(self.report["points"])

    def test_optional(self):
        self.t.opts["independent_verification"] = False
        self.send("review", [dict(REQUIRED, verification_required=False)], ["N1"])
        self.assertEqual(self.sent, [3])

    def test_malformed_arguments(self):
        self.t.opts["independent_verification"] = False
        self.send("review", [dict(REQUIRED, arguments="bad json")], ["N1"])
        self.assertFalse(self.sent)

    def race(self, change_on, fs):
        r = self.r
        calls = []

        def current(n, cid):
            calls.append(cid)
            if len(calls) == change_on:
                r.version = "new"
            return dict(user=dict(id=7), body="@bot review")

        r.current_comment = current
        self.send("review", fs, ["N1"] if fs else [], status="stale")
        self.assertFalse(r.posts)

    def test_inline_race(self):
        self.race(3, [F])
        self.assertFalse(self.sent)

    def test_overall_race(self):
        self.race(2, [])

    def test_final_race(self):
        self.race(4, [F])
        self.assertEqual(self.sent, [3])

    def test_confirmed_required(self):
        with patch.object(Engine, "run", return_value=dict(result="confirmed")):
            self.send(
                "review",
                [REQUIRED],
                ["N1"],
                [dict(check("N1", "open"), local_relation="direct", chain="direct",
                      counterexample="guard absent", anchor_role="cause", anchor_line=3,
                      anchor_reason="invalid call", citations=[dict(path="kernel.py", line=3, code="bad()")])],
            )
        self.assertEqual(self.sent, [3])

    def test_unrelated_required(self):
        with patch.object(Engine, "run", return_value=dict(result="confirmed")):
            self.send(
                "review",
                [REQUIRED],
                ["N1"],
                [dict(check("N1", "open"), local_relation="unrelated")],
            )
        self.assertFalse(self.sent)

    def test_high_risk_conflict(self):
        self.send("review", [F], ["N1"])
        self.send(
            "recheck",
            [dict(DRIFT, severity="P1")],
            [],
            [check("N1", "open")],
            [check("R1-1", "unknown")],
        )
        self.assertEqual(self.sent, [3])
        self.assertIsNone(self.report["points"])
        self.assertEqual(self.baseline, 0)

    def test_partial_fresh_receipt_without_promoting_session(self):
        self.send("review fresh", [F], ["N1"], partial=True)
        self.assertEqual(
            self.t.db.execute("SELECT count(*) FROM pr_sessions").fetchone()[0], 0
        )
        self.send("review fresh", [DRIFT], ["N1"])
        self.assertEqual(self.sent, [3])
        self.assertEqual(self.report["rows"][1]["refs"], ["R1-1"])
        self.assertEqual(self.report["origins"]["R1-1"], ["0", "old"])

    def test_unscored_required_missing(self):
        self.t.opts["independent_verification"] = False
        self.send("review", [REQUIRED])
        self.assertIsNone(self.report["points"])
        self.assertNotEqual(self.baseline, 1)
