"""Offline end-to-end checks for the post6.5 source budget and scoring gate."""

import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

import agent
import context
import metrics
import planning
import reports
import review_memory
import source_budget as sb
from options import options
from regression_fixtures import module_reply
from test_v6 import HEAD, result
from twin import Twin

MOE = {
    "mindiesd/layers/fused_moe.py": 7837,
    "mindiesd/layers/moe/experts_selector.py": 2613,
    "mindiesd/layers/moe/moe.py": 14511,
    "mindiesd/layers/moe/moe_context.py": 20842,
    "mindiesd/layers/moe/moe_dataclass.py": 3532,
    "tests/UT/layers/moe/test_moe_context.py": 15133,
    "tests/UT/layers/moe/test_selector_cpu_contract.py": 2375,
    "tests/UT/layers/test_fused_moe_cpu.py": 2663,
    "tests/ops/layers/moe/test_experts_selector.py": 7354,
}
DIFF = "@@ -1 +1 @@\n-x=0\n+x=1"
SRC = """import math
SCALE = 10
def helper(x):
    return math.sqrt(x)
class Wrapper:
    @staticmethod
    def compute(x):
        return SCALE*helper(x)
def caller(x):
    return Wrapper.compute(x)
def other():
    return 42
"""
CHANGE = "@@ -8 +8 @@\n-        return x\n+        return SCALE*helper(x)"


def collect(sources, diffs=None, related=None, old=None, **opts):
    diffs = diffs or {p: DIFF for p in sources}
    d = dict(
        command="review fresh",
        files=[dict(path=p, diff=v) for p, v in diffs.items()],
        snapshot={},
        head=HEAD,
        skipped=0,
    )

    def fetch(repo, p, ref, limit):
        if sources.get(p) is None:
            raise OSError()
        return sources[p]

    with (
        patch.object(
            context, "tree", return_value=(dict.fromkeys(sources, "100644"), True)
        ),
        patch.object(context, "read", fetch),
    ):
        d["context"] = context.collect(
            Mock(github=False), d, dict(options(), **opts), old or {}, related or []
        )
    return d


class Budget(TestCase):
    def run_review(self, d, **changes):
        m = review_memory.Memory(
            Path("."), {}, ephemeral=True, opts=dict(options(), **changes)
        )
        token = review_memory.current.set(m)
        self.addCleanup(review_memory.current.reset, token)

        def fake(prompt, path, schema):
            if schema == "module.json":
                return module_reply()
            self.assertEqual(schema, "schema.json")
            self.packet = json.loads(prompt.splitlines()[-1])["pr"]
            return result()

        with patch.object(agent, "invoke", fake):
            text = agent.review(d)
        return text, m.audit

    def test_1289(self):
        sources = {p: "x=1\n".ljust(n) for p, n in MOE.items()}
        d = collect(sources)
        text, audit = self.run_review(d)
        info = d["_quality"]["source_coverage"]
        self.assertEqual(info["recovered_chars"], 4860)
        self.assertEqual(info["reads"], 9)
        self.assertEqual(self.packet["context"]["head"], sources)
        self.assertEqual(audit["coverage"]["covered"], 9)
        self.assertNotIn("辅助材料", text)
        self.assertEqual(audit["coverage"]["grade"], "A")

    def test_limits(self):
        for n, size, expected in [
            (1, 10, 60000),
            (6, 1, 90000),
            (15, 1, 90000),
            (16, 1, 120000),
            (31, 1, 120000),
            (1, 60001, 120000),
        ]:
            with self.subTest(n=n, size=size):
                reads, chars, held, remaining = sb.limits(
                    [dict(diff="x" * size)] * n, options()
                )
                self.assertEqual((reads, chars), (24, expected))
                self.assertTrue(0.10 <= remaining / chars <= 0.25)
                self.assertGreater(held, 0)

    def test_reclaim_reads(self):
        d = collect({str(i) + ".py": "x=1" for i in range(11)}, max_context_files=10)
        self.assertEqual(len(d["context"]["head"]), 9)
        self.assertEqual(d["_source_budget"]["recovered_reads"], 1)

    def test_last_read_and_last_character(self):
        d = collect({str(i) + ".py": "x=1" for i in range(24)})
        self.assertEqual(len(d["context"]["head"]), 24)
        for n in (60000, 60001):
            with self.subTest(n=n):
                d = collect({"x.py": "x=1".ljust(n)}, max_extra_context_chars=60000)
                self.assertEqual("x.py" in d["context"]["head"], n == 60000)
                self.assertLessEqual(d["_source_budget"]["initial_chars"], 60000)
                if n == 60000:
                    self.assertEqual(d["_source_budget"]["recovered_chars"], 6000)

        # The first retry uses exactly the released portion, leaving just
        # enough for the last changed file.
        d = collect({"a.py": "x" * 54000, "b.py": "x" * 4000, "c.py": "x" * 2000})
        self.assertEqual(len(d["context"]["head"]), 3)

    def test_deleted_history(self):
        d = collect(
            {"old.py": None},
            {"old.py": "@@ -1 +0,0 @@\n-return"},
            old={"open": {"R1": "old"}, "anchors": {"R1": ["old.py", 1]}},
        )
        self.assertEqual(d["_critical"], [])
        self.assertEqual(
            sb.python_sections(
                "x.py", SRC, CHANGE + "\n@@ -12 +11,0 @@\n-def gone():", 500
            ),
            [],
        )

    def test_priority(self):
        key = "src/important/implementation.py"
        d = collect({"a.md": "x", "test_z.py": "x", key: "x=1"}, max_context_files=1)
        self.assertIn(key, d["context"]["head"])
        d = collect(
            {key: "x=1", "history.py": "x=1"},
            max_context_files=1,
            old=dict(open={"R1": "open"}, anchors={"R1": ["history.py", 1]}),
        )
        self.assertIn("history.py", d["context"]["head"])

    def test_structured(self):
        rows = sb.python_sections("impl.py", SRC, CHANGE, 500)
        text = "".join(x["text"] for x in rows)
        for term in (
            "class Wrapper:",
            "@staticmethod",
            "def caller",
            "def helper",
            "SCALE =",
            "import math",
        ):
            self.assertIn(term, text)
        self.assertNotIn("def other", text)
        self.assertEqual(sb.supplied(dict(fragments=rows)), {"impl.py"})
        self.assertFalse(sb.supplied(dict(fragments=rows[:-1])))
        self.assertFalse(sb.python_sections("x.py", SRC, CHANGE, 10))
        self.assertFalse(sb.python_sections("x.py", SRC + "def invalid(", CHANGE, 500))
        self.assertFalse(
            sb.python_sections("x.py", SRC, CHANGE.replace("SCALE", "WRONG"), 500)
        )

    def test_structured_grade(self):
        d = collect(
            {"impl.py": SRC + "#pad\n" * 100},
            {"impl.py": CHANGE},
            max_extra_context_chars=300,
        )
        text, audit = self.run_review(d)
        self.assertEqual(audit["coverage"]["grade"], "A")
        self.assertEqual(audit["coverage"]["covered"], 1)
        self.assertIsNotNone(audit["points"])
        self.assertNotIn("辅助材料", text)
        self.assertNotIn("impl.py", d["context"]["head"])

    def test_optional(self):
        d = collect(
            {"impl.py": "x=1"},
            related=[dict(required=False, unavailable=True, number=3, kind="issues")],
        )
        text, audit = self.run_review(d)
        self.assertNotIn("辅助材料", text)
        self.assertEqual(audit["coverage"]["grade"], "B")
        self.assertIn("100/100", text)

    def test_critical(self):
        d = collect({"impl.py": None})
        text, audit = self.run_review(d)
        self.assertEqual(d["_quality"]["coverage"], "C")
        self.assertIn("impl.py", text)
        self.assertIsNone(audit["points"])
        self.assertIn("需人工确认", text)
        t = Twin(":memory:", "bot")
        self.addCleanup(t.db.close)
        report = reports.score(t.db, "a", 1, audit, "fp")
        self.assertIn("关键源码 0/1", report)
        self.assertIn("暂不评分", report)

    def test_whole_file(self):
        for diff, critical in [
            ("@@ -0,0 +1 @@\n+foo", False),
            ("@@ -1 +0,0 @@\n-foo", False),
            ("@@ -0,0 +1,2 @@\n+foo", True),
            ("@@ -1 +2,0 @@\n-foo", True),
        ]:
            with self.subTest(diff=diff):
                self.assertEqual(sb.critical(dict(path="a.py", diff=diff)), critical)

    def test_split_same_score(self):
        src = {p: "x=1\n".ljust(n) for p, n in MOE.items()}
        full = collect(src)
        split = collect(src)
        _, a = self.run_review(full)
        _, b = self.run_review(split, module_chars=80)
        self.assertGreater(split["_quality"]["modules"], 1)
        self.assertEqual(a["coverage"], b["coverage"])
        self.assertEqual(a["points"], b["points"])

    def test_budget_exhausted(self):
        d = collect(
            {"k.cpp": "x=1\n" * 10000}, {"k.cpp": DIFF}, max_extra_context_chars=50
        )
        text, audit = self.run_review(d)
        self.assertIn("暂不评分", text)
        self.assertEqual(audit["coverage"]["grade"], "C")
        self.assertLessEqual(d["_quality"]["source_coverage"]["sent_chars"], 50)

    def test_trim(self):
        d = collect({"impl.py": "x=1\n" + "#" * 9000})
        packet = dict(files=d["files"], context=d["context"])
        planning.fit_review("", packet, {}, [], False, 500, None)
        self.assertNotIn("impl.py", packet["context"]["head"])
        self.assertEqual(sb.audit(d, packet, set())["covered"], 1)
        packet["context"]["fragments"] = []
        self.assertEqual(sb.audit(d, packet, set())["missing"], ["impl.py"])

    def test_module_visibility(self):
        d = collect({"a.py": "x=1\n" * 2000})
        for limit, expected in [(3000, set()), (30000, {"a.py"})]:
            delivered = set()
            planning.summarize(
                d,
                [d["files"]],
                [],
                "",
                "auto",
                Mock(return_value=module_reply()),
                limit=limit,
                delivered=delivered,
            )
            self.assertEqual(delivered, expected)

    def test_metrics(self):
        t = Twin(":memory:", "bot")
        self.addCleanup(t.db.close)
        d = collect({"a.py": "x=1"})
        self.run_review(d)
        t.db.execute(
            "insert into tasks(repo,task_id,pr,cmd,status) values('a','1',1,'review','done')"
        )
        t.db.execute(
            "insert into telemetry values('a','1',?)", (json.dumps(d["_quality"]),)
        )
        info = metrics.aggregate(t.db)["source_coverage"]
        self.assertEqual(info["critical_coverage"], 1)
        self.assertEqual(info["totals"]["reads"], 1)
        self.assertIsNone(info["supplement_success"])


class Followup(TestCase):
    def test_fresh_then_recheck(self):
        from test_v621 import Regression, F, check

        case = Regression()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.send("review", [F], ["N1"])
        text = case.send("review fresh")
        self.assertNotIn("历史问题复核", text)
        self.assertIn("建议合入", text)
        self.assertEqual(case.history["untouched"], ["R1-1"])
        self.assertEqual(case.history["checks"], {})
        self.assertIn("R1-1", case.history["open"])
        self.assertIn("R1-1", case.history["anchors"])
        fixed = check("R1-1", "fixed")
        text = case.send("recheck", checks=[fixed], follow=[fixed])
        self.assertIn("R1-1 已修复", text)
        self.assertNotIn("R1-1", case.history["open"])

    def test_1311(self):
        doc = "examples/magi-2/infer.md"
        impl = "src/eagle_quant_batch_matmul_swiglu_infershape.cpp"
        data = collect(
            {doc: "guide", impl: "unrelated", "examples/magi-2/infer_lightx2v.md": "ok"},
            {doc: "+`configs/external.json`\n+[recipe](infer_lightx2v.md)\n+[broken](missing.md)"},
        )
        ctx = data["context"]
        self.assertEqual(list(ctx["head"]), [doc])
        self.assertEqual(ctx["missing"], ["examples/magi-2/missing.md"])
        self.assertEqual(ctx["present"], ["examples/magi-2/infer_lightx2v.md"])
        self.assertEqual(data["_source_budget"]["reads"], 1)

    def test_mixed_dependencies(self):
        index = dict.fromkeys(["src/test_route.py", "ops/infershape.cpp", "src/routers.py",
                               "ops/local_moe_ffn.cpp", "test_moe.py",
                               "docs/caller.py", "src/route.h"], "100644")
        self.assertEqual(planning.dependencies({"docs/infer.md", "src/route.py", "moe.py"}, index),
                         ["src/route.h", "src/test_route.py", "test_moe.py"])

    def test_deployment_claim_review(self):
        import adjudication
        import claim_evidence
        from test_post6 import material, review

        for raw, decision, expected in [("3", "bounded", "2"), ("2", "supported", "3")]:
            d = material()
            d["snapshot"]["title"] = "部署指南"
            d["file_scope"] = planning.file_scope(d)
            a = review(raw, status="supported", gap="")
            audit = adjudication.inspect(a, d, d, "p", "r", {}, None)
            invoke = Mock(return_value=dict(status=decision, reason="已核对部署验收范围"))
            claim_evidence.check(a, d, invoke, "auto", {}, audit, d)
            self.assertEqual(invoke.call_count, 1)
            self.assertIn("纯部署指南", invoke.call_args.args[0])
            self.assertEqual(a["ratings"][3]["value"], expected)

    def test_deferred_before_optional(self):
        d = collect({"src.py": "x" * 59000, "a.md": "b" * 9000})
        self.assertIn("src.py", d["context"]["head"])
        self.assertLessEqual(d["_source_budget"]["initial_chars"], 60000)

    def test_modified_zero_context(self):
        for diff in ("@@ -0,0 +1 @@\n+start", "@@ -1 +0,0 @@\n-old"):
            files, _ = planning.select([dict(filename="a.py", status="modified", patch=diff)], 1, 500, 1)
            self.assertTrue(sb.critical(files[0]))

    def test_atomic_trim(self):
        rows = sb.python_sections("impl.py", SRC, CHANGE, 500)
        packet = dict(files=[], context=dict(fragments=rows))
        planning.fit_review("", packet, {}, [], False, 300, None)
        self.assertFalse(packet["context"]["fragments"])

    def test_known_absent_side(self):
        rows = [
            dict(filename="guide.md", patch=dict(new_file=True, diff="@@ -0,0 +1 @@\n+new")),
            dict(filename="old.py", status="removed", patch="@@ -1 +0,0 @@\n-old"),
        ]
        files, _ = planning.select(rows, 2, 500, 1)
        d = dict(files=files, head=HEAD, snapshot=dict(merge_base="b" * 40))
        with patch.object(context, "tree", return_value=({"guide.md":"100644"}, True)), \
                patch.object(context, "read", return_value="new") as read:
            ctx = context.collect(Mock(github=False), d, options(), {}, [])
            self.assertEqual(ctx["missing"], [])
            self.assertEqual(ctx["unavailable"], [])
            self.assertEqual(ctx["before"], {})
            self.assertEqual(ctx["head"], {"guide.md":"new"})
            self.assertEqual(read.call_count, 1)
