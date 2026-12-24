import json
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4
import agent, context, review_memory
import test_v621 as fixtures
from test_v6 import finding, result
from test_inline import DIFF


def scored(*items):
    a = result(*items)
    a["ratings"][1].update(
        value="1", refs=["N1"], details=["bad input"], evidence="bad input"
    )
    return a


def resolution(**overrides):
    return dict(
        dict(
            id="G1",
            status="resolved",
            path="kernel.py",
            line=3,
            code="bad()",
            conclusion="上游执行了校验",
            reason="调用前检查输入范围",
        ),
        **overrides,
    )


class Delivery(TestCase):
    setUp = fixtures.Regression.setUp

    def run_review(
        self, final, high=None, gap="", gap_verdict="resolved", supplement=False
    ):
        self.r.changes = lambda n: (
            [
                dict(path="kernel.py", diff=DIFF),
                dict(path="other.py", diff="@@ -0,0 +1 @@\n+" + "x" * 60000),
            ],
            0,
        )
        self.r.requests.append((1, "review"))
        self.verified = {}
        answers = iter(
            [dict(result(high), partial=True, gap="aux.py"), final]
            if supplement
            else [final]
        )

        def collect(repo, data, *args):
            if supplement:
                data["_supplement"] = lambda gap: [
                    dict(path="aux.py", side="head", start=1, text="pass")
                ]
            return {}

        def invoke(prompt, path, schema):
            if schema == "route.json":
                return dict(operators=[], topics=[], uncertain=False)
            if schema == "module.json":
                own = (
                    json.loads(prompt.splitlines()[-1])["files"][0]["path"]
                    == "kernel.py"
                )
                return dict(
                    findings=[high] if own and high and not supplement else [],
                    contracts="",
                    gap=gap if own else "",
                )
            if schema == "verify.json":
                self.verified = json.loads(prompt.splitlines()[-1])["items"]
                return dict(
                    checks=[
                        fixtures.check(k, gap_verdict if k.startswith("G") else "open")
                        for k in self.verified
                    ]
                )
            review_memory.current.get().sid = str(uuid4())
            return next(answers)

        with (
            patch.object(agent, "invoke", invoke),
            patch.object(agent, "skill", return_value=""),
            patch.object(context, "collect", collect),
        ):
            self.t.poll(self.r)
            self.t.drain(self.r)
        status, self.baseline, self.body, raw = self.t.db.execute(
            "select status,baseline,answer,review_json from tasks"
        ).fetchone()
        self.assertEqual(status, "done")
        self.history = json.loads(raw)

    def test_collision(self):
        h = finding(
            trigger="other",
            line=4,
            code="more()",
            title="other bug",
            impact="other impact",
            evidence="other evidence",
        )
        self.run_review(scored(finding()), high=h)
        self.assertCountEqual(self.sent, [3, 4])
        self.assertEqual(len(self.history["roots"]), 2)
        self.assertFalse(self.baseline)

    def drift(self, supplement):
        self.run_review(
            scored(finding()), high=finding(root="other wording"), supplement=supplement
        )
        self.assertEqual(self.sent, [3])
        self.assertEqual(self.history["score"], 83)
        self.assertTrue(self.baseline)

    def test_modules(self):
        self.drift(False)

    def test_supplement(self):
        self.drift(True)

    def test_invalid_ref(self):
        self.run_review(scored(), high=finding())
        self.assertIsNone(self.history["score"])
        self.assertFalse(self.baseline)
        self.assertEqual(self.sent, [3])

    def test_internal_ref(self):
        a = scored()
        a["ratings"][1]["refs"] = ["S1"]
        self.run_review(a, high=finding())
        self.assertIsNone(self.history["score"])

    def test_contradiction(self):
        a = dict(
            result(),
            recommendation="建议合入",
            gap_checks=[
                dict(
                    resolution(reason="仍缺少契约，无法确认"),
                    evidence="kernel.py:3 仍缺少契约，无法确认",
                )
            ],
        )
        self.run_review(a, gap="输入契约")
        self.assertFalse(self.baseline)
        self.assertNotIn("建议合入", self.body)
        self.assertIn("暂不评分", self.body)

    def test_independent(self):
        a = dict(result(), gap_checks=[resolution()])
        self.run_review(a, gap="输入契约", gap_verdict="unknown")
        self.assertIn("G1", self.verified)
        self.assertFalse(self.baseline)

    def test_resolved(self):
        self.run_review(dict(result(), gap_checks=[resolution()]), gap="输入契约")
        self.assertIn("G1", self.verified)
        self.assertTrue(self.baseline)


class Boundaries(TestCase):
    def test_root_missing(self):
        self.assertEqual(context.gap_paths({"a/utils.py": "100644"}, "./utils.py"), [])
        self.assertEqual(
            context.gap_paths({"a/src/utils.py": "100644"}, "./src/utils.py"), []
        )

    def test_wrong_source(self):
        import planning

        packet = dict(files=[dict(path="kernel.py", diff=DIFF)])
        for r in (
            resolution(line=4),
            resolution(code="not_bad()"),
            resolution(reason=""),
            resolution(line=0),
            resolution(conclusion="无法确认"),
            resolution(line=True),
        ):
            self.assertFalse(planning.valid_resolution(r, packet))
        self.assertTrue(planning.valid_resolution(resolution(), packet))

    def test_stage_and_budget(self):
        from pathlib import Path
        from types import SimpleNamespace
        import efficiency
        import metrics
        from twin import Twin

        stats = dict(calls=0, token_budget=100)
        tok = agent.usage.set(stats)
        self.addCleanup(agent.usage.reset, tok)

        def run(cmd, **kwargs):
            Path(cmd[cmd.index("-o") + 1]).write_text(
                json.dumps(dict(findings=[], contracts="", gap=""))
            )
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    dict(
                        type="turn.completed",
                        usage=dict(input_tokens=90, output_tokens=10),
                    )
                ),
            )

        with patch("agent.subprocess.run", run):
            agent.invoke("", "/usr/bin/true", "module.json")
            with self.assertRaises(efficiency.BudgetExceeded):
                agent.invoke("", "/usr/bin/true", "schema.json")
        self.assertEqual(stats["blocked_stage"], "review")
        t = Twin(":memory:", "bot")
        self.addCleanup(t.db.close)
        t.db.execute(
            "insert into tasks(repo,task_id,pr,cmd,status) values('x','1',1,'review','failed')"
        )
        t.db.execute("insert into telemetry values('x','1',?)", (json.dumps(stats),))
        report = metrics.aggregate(t.db)
        self.assertEqual(report["stages"]["module"]["input_tokens"], 90)
        self.assertEqual(report["budget_blocked"]["review/tokens"], 1)
        self.assertIsNone(report["score_rate"])
