import json
from unittest import TestCase
from unittest.mock import patch

import agent
import context
import evaluate
import metrics
import review_memory
import test_v621 as fixtures
from options import options
from test_automatic import snapshot
from test_inline import DIFF
from test_scheduler import Fake
from test_v6 import HEAD, finding, result
from verification.engine import Engine


class Synthesis(TestCase):
    def review(self, final, high=None, first=None, gap="", verdict="unknown"):
        files = [dict(path="kernel.py", diff=DIFF)]
        if first is None:
            files.append(dict(path="other.py", diff=DIFF))
        d = dict(
            head=HEAD,
            files=files,
            _supplement=lambda text: (
                [dict(path="aux.py", side="head", start=1, text="pass")] if text else []
            ),
        )
        m = review_memory.Memory(None, {}, opts=dict(options(), module_chars=len(DIFF)))
        token = review_memory.current.set(m)
        self.addCleanup(review_memory.current.reset, token)
        self.verified = {}
        replies = iter([first, final] if first else [final, final])

        def invoke(prompt, path, schema):
            if schema == "module.json":
                own = (
                    json.loads(prompt.splitlines()[-1])["files"][0]["path"]
                    == "kernel.py"
                )
                return dict(
                    findings=[high] if own and high else [],
                    contracts="",
                    gap=gap if own else "",
                )
            if schema == "verify.json":
                self.verified = json.loads(prompt.splitlines()[-1])["items"]
                return dict(checks=[fixtures.check(k, verdict) for k in self.verified])
            return next(replies)

        with (
            patch.object(agent, "invoke", invoke),
            patch.object(agent, "skill", return_value=""),
        ):
            self.body = agent.review(d)
        self.m = m
        return d["_quality"]["coverage"]

    def test_downgrade(self):
        self.assertEqual(
            self.review(result(finding(severity="P3", value="low")), finding()), "C"
        )
        self.assertIn("P1", [f["severity"] for f in self.verified.values()])
        self.assertIsNone(self.m.result["score"])

    def test_supplement_loss(self):
        first = dict(result(finding(severity="P0")), partial=True, gap="aux.py")
        self.assertEqual(self.review(result(), first=first, verdict="open"), "C")
        self.assertEqual(self.m.inline_plan[0]["severity"], "P0")
        self.assertIn("暂不评分", self.body)

    def test_refuted(self):
        self.assertEqual(
            self.review(result(), finding(), verdict="false_positive"), "A"
        )
        self.assertTrue(self.verified)
        self.assertFalse(self.m.inline_plan)

    def test_same_cause_once(self):
        final = result(finding(severity="P2"))
        final["ratings"][1].update(
            value="1", refs=["N1"], evidence="bad input", details=["bad input"]
        )
        self.assertEqual(self.review(final, finding(), verdict="open"), "A")
        self.assertEqual(len(self.verified), 2)
        self.assertEqual([item["severity"] for item in self.m.inline_plan], ["P1"])
        self.assertEqual(self.m.result["score"], 83)
        self.assertEqual(self.m.audit["rows"][1]["refs"], ["R1-1"])

    def test_conflicting_counterevidence(self):
        first = dict(result(finding()), partial=True, gap="aux.py")
        self.assertEqual(self.review(result(), first=first, verdict="unknown"), "C")
        self.assertFalse(self.m.inline_plan)
        self.assertIsNone(self.m.result["score"])

    def test_module_gap(self):
        for rows in (
            [],
            [dict(id="G1", status="resolved", evidence="")],
            [dict(id="G1", status="unresolved", evidence="unknown")],
            [dict(id="G1", status="resolved", evidence="kernel.py:999 不存在")],
        ):
            self.assertEqual(
                self.review(dict(result(), gap_checks=rows), gap="缺少契约"), "C"
            )
            self.assertIsNone(self.m.result["score"])

    def test_gap_evidence(self):
        row = dict(
            id="G1", status="resolved", evidence="kernel.py:3 bad() 证明发生调用"
        )
        self.assertEqual(
            self.review(dict(result(), gap_checks=[row]), gap="缺少调用证据"), "C"
        )
        row = dict(
            id="G1",
            status="resolved",
            path="kernel.py",
            line=3,
            code="bad()",
            reason="第三行直接调用 bad",
            conclusion="调用存在",
        )
        self.assertEqual(
            self.review(
                dict(result(), gap_checks=[row]), gap="缺少调用证据", verdict="resolved"
            ),
            "A",
        )
        self.assertEqual(
            self.review(dict(result(), gap_checks=[row, row]), gap="缺少调用证据"), "C"
        )


class Flow(TestCase):
    setUp = fixtures.Regression.setUp
    send = fixtures.Regression.send

    def test_score_invalidated(self):
        self.t.opts["focused_recheck"] = True
        self.r.changes = lambda n: (
            [dict(path="kernel.py", diff=DIFF), dict(path="other.py", diff="+y")],
            0,
        )
        self.send("review", [fixtures.F], ["N1"])
        c = fixtures.check("R1-1", "false_positive")
        self.send("recheck", checks=[c], follow=[c])
        self.calls.clear()
        body = self.send("score")
        self.assertNotIn("R1-1", body)
        self.assertIn("100/100", body)
        self.send("score")
        self.assertEqual(self.calls.count("schema.json"), 1)

    def test_fallback(self):
        self.send("incremental")
        self.assertEqual(metrics.aggregate(self.t.db)["score_rate"], 1)


class Evidence(TestCase):
    def test_priority(self):
        idx = {
            p: "100644"
            for p in (
                "x.py",
                "a/utils.py",
                "b/utils.py",
                "target/utils.py",
                "mod/other.py",
            )
        }
        repo = Fake()
        repo.api = lambda: None
        d = dict(
            head=HEAD,
            snapshot=dict(merge_base="b" * 40),
            files=[dict(path="x.py", diff="+x")],
        )
        with (
            patch.object(context, "tree", return_value=(idx, True)),
            patch.object(context, "read", return_value="pass"),
        ):
            context.collect(repo, d, options(), {}, [])
            self.assertFalse(d["_supplement"]("缺少 utils.py"))
            items = d["_supplement"]("缺少 target/utils.py")
            self.assertEqual([i["path"] for i in items], ["target/utils.py"] * 2)
            self.assertEqual(d["_supplement"]("other.py")[0]["path"], "mod/other.py")

    def test_path_boundaries(self):
        idx = {p: "100644" for p in ("utils.py", "a/utils.py", "pkg/ops/src.py")}
        self.assertEqual(context.gap_paths(idx, "utils.py"), [])
        self.assertEqual(context.gap_paths(idx, "./utils.py"), ["utils.py"])
        self.assertEqual(context.gap_paths(idx, "ops/src.py:51"), ["pkg/ops/src.py"])
        self.assertEqual(context.gap_paths(idx, "a/utils.py.bak"), [])

    def test_regex(self):
        code = """import re
re.compile(r"['a]")
re.compile(r"[" + suffix)
re.compile(r"[")
"""
        e = Engine(snapshot({"a.py": code}), options())
        e.preflight()
        self.assertEqual(
            [r["result"] for r in e.records if r["validator"] == "regex"],
            ["refuted", "inconclusive", "confirmed"],
        )

    def test_hook(self):
        d = snapshot(
            {
                ".pre-commit-config.yaml": "repos:\n- repo: local\n  hooks:\n  - id: py\n    files: '\\.py$'"
            }
        )
        e = Engine(d, options())
        e.preflight()
        row = e.records[-1]
        self.assertIs(row["actual"], False)
        self.assertEqual(row["result"], "inconclusive")

    def test_min_budget(self):
        d = snapshot({"a.py": "def f(x): pass\nf()"})
        e = Engine(d, dict(options(), max_verifications_per_review=1))
        e.preflight()
        row = e.run(
            "N1", dict(path="a.py", validator="python", op="arity", symbol="f", line=2)
        )
        self.assertEqual(row["result"], "confirmed")

    def test_time_reserve(self):
        e = Engine(snapshot({"x.py": "pass"}), dict(options(), total_timeout=2))
        with patch(
            "verification.engine.worker", return_value=dict(result="refuted")
        ) as worker:
            e.preflight()
            self.assertLessEqual(worker.call_args.args[1], 1)

    def test_budget_two(self):
        d = snapshot({"a.py": "def f(x): pass\nf()"})
        e = Engine(d, dict(options(), max_verifications_per_review=2))
        e.preflight()
        self.assertEqual(len(e.records), 1)
        self.assertEqual(
            e.run(
                "N1",
                dict(path="a.py", validator="python", op="arity", symbol="f", line=2),
            )["result"],
            "confirmed",
        )

    def test_broken_body(self):
        render = agent.render

        def broken(*args):
            render(*args)
            return "broken"

        with patch.object(agent, "render", broken):
            self.assertTrue(
                evaluate.evaluate([json.loads(evaluate.CASES.read_text())[0]])[
                    "failures"
                ]
            )
