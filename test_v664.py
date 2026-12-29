"""Recheck scope, issue lifecycle and delivery policy on an isolated repo."""

import json
from unittest import TestCase

import inline
import recheck
from test_inline import DIFF
import test_v621 as fixtures
from test_v621 import F, G, H, check


def proof(**extra):
    row = dict(
        check("N1", "open"),
        consequence="defect",
        reachability="wrapper calls kernel.py:3 without a guard",
    )
    row.update(extra)
    return row


class Recheck(TestCase):
    setUp = fixtures.Regression.setUp
    send = fixtures.Regression.send
    push_revision = fixtures.Regression.push_revision

    def stats(self):
        return json.loads(
            self.t.db.execute(
                "select data from telemetry order by rowid desc limit 1"
            ).fetchone()[0]
        )

    def test_same_snapshot(self):
        self.send("review", [F], ["N1"])
        closed = check("R1-1", "fixed")
        text = self.send(
            "recheck", [dict(H, severity="P3")], ["N1"], [closed], [closed]
        )
        self.assertIn("已修复 1", text)
        self.assertIn("新发意见 0", text)
        self.assertEqual(self.sent, [3])
        self.assertEqual(self.stats()["decisions"]["N1"], "advisory")
        self.send("recheck", [F], ["N1"], [proof()])
        self.assertFalse(self.history["open"])
        self.assertEqual(self.sent, [3])
        self.assertEqual(self.stats()["decisions"]["N1"], "already_closed")

    def test_late_optimization(self):
        self.send("review")
        text = self.send("recheck", [F], ["N1"], [proof(consequence="advisory")])
        self.assertFalse(self.sent)
        self.assertNotIn("bad input", text)
        self.assertFalse(self.history["open"])

    def test_unreachable(self):
        self.send("review")
        self.send("recheck", [F], ["N1"], [proof(reachability="无法确认底层入口")])
        self.assertFalse(self.sent)

    def test_material_claim(self):
        self.send("review")
        self.send("recheck", [F], ["N1"], [proof(consequence="invalid_claim")])
        self.assertEqual(self.sent, [3])
        self.assertEqual(self.stats()["attribution"]["N1"], "material")

    def test_failed_verification(self):
        self.send("review")
        self.send("recheck", [F], ["N1"], RuntimeError())
        self.assertFalse(self.sent)
        self.assertIsNone(self.history["score"])
        self.assertEqual(self.baseline, 0)

    def test_high_risk(self):
        self.send("review")
        self.send("recheck", [dict(F, severity="P1")], ["N1"], [check("N1", "open")])
        self.assertEqual(self.sent, [3])
        self.assertEqual(self.stats()["attribution"]["N1"], "risk")

    def test_old_line_in_changed_file(self):
        self.send("review")
        self.push_revision("new", DIFF.replace("more()", "changed()"))
        self.send("recheck", [dict(F, severity="P3")], ["N1"], [proof()])
        self.assertFalse(self.sent)
        self.assertEqual(self.stats()["attribution"]["N1"], "prior")

    def test_changed_line(self):
        self.send("review", partial=True)
        self.push_revision("new", DIFF.replace("bad()", "changed()"))
        self.send(
            "recheck", [dict(F, code="changed()", severity="P3")], ["N1"], [proof()]
        )
        self.assertEqual(self.sent, [3])
        self.assertEqual(self.stats()["attribution"]["N1"], "changed")

    def test_legacy_head(self):
        self.send("review")
        self.history.pop("line_snapshot")
        self.t.db.execute("update tasks set review_json=?", (json.dumps(self.history),))
        self.push_revision("next", DIFF)
        text = self.send("recheck", [dict(F, severity="P3")], ["N1"])
        self.assertIn("无法可靠比较", text)
        self.assertEqual(self.stats()["comparison"], "unknown")
        self.assertFalse(self.sent)

    def test_first_recheck(self):
        self.send("recheck", [dict(F, severity="P3")], ["N1"])
        self.assertEqual(self.sent, [3])
        self.assertIsNone(self.stats()["comparison"])

    def test_fresh_not_suppressed(self):
        self.send("review")
        self.send("review fresh", [dict(G, severity="P3")], ["N1"])
        self.assertEqual(self.sent, [3])

    def test_focus_does_not_regrade(self):
        self.r.changes = lambda n: (
            [dict(path="kernel.py", diff=DIFF), dict(path="other.py", diff=DIFF)],
            0,
        )
        self.send("review", [F], ["N1"])
        text = self.send("recheck", follow=[check("R1-1", "open")])
        self.assertIn("仍存在 1", text)
        self.assertIn("聚焦复检覆盖 1/2", text)
        self.assertNotIn("五维评分", text)
        self.assertNotIn("建议合入", text)
        self.assertEqual(self.baseline, 0)
        self.assertFalse(self.report)


class Scope(TestCase):
    def setUp(self):
        self.files = [dict(path="kernel.py", diff=DIFF)]
        self.previous = dict(
            head="a", base="base", line_snapshot=recheck.snapshot(self.files)
        )

    def test_unreliable(self):
        for base, skip in [("base", 1), ("different", 0), (None, 0)]:
            self.assertEqual(
                recheck.scope(self.previous, "a", base, self.files, skip)["mode"],
                "unknown",
            )

    def test_moved_code(self):
        moved = [dict(path="other.py", diff=DIFF.replace("+2,3", "+8,3"))]
        self.assertFalse(
            recheck.scope(self.previous, "b", "base", moved, 0)["changed_lines"]
        )

    def test_indirect_requires_real_change(self):
        files = self.files + [dict(path="caller.py", diff="@@ -0,0 +1 @@\n+call(0)")]
        scope = recheck.scope(self.previous, "b", "base", files, 0)
        index = {f["path"]: inline.additions(f["diff"]) for f in files}
        candidate = dict(F, severity="P3")
        for code, line, expected in [
            ("call(0)", 1, "indirect"),
            ("call(1)", 1, "advisory"),
            ("call(0)", True, "advisory"),
            ("call(0)", 2, "advisory"),
        ]:
            verdict = proof(cause_path="caller.py", cause_line=line, cause_code=code)
            self.assertEqual(
                recheck.disposition(scope, candidate, "prior", verdict, index), expected
            )
