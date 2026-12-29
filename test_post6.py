"""Regression cases for evidence reconciliation and host decisions."""

from copy import deepcopy
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

import adjudication as a
import agent
import claim_evidence as ce
import efficiency
import review_memory
from test_v6 import finding, result, HEAD


def material():
    return dict(
        command="review",
        head=HEAD,
        snapshot=dict(title="docs", base="abc", body="通过 6/6。已记录限制。"),
        context=dict(
            related=[
                dict(kind="issues", number=658, required=True, body="验收范围"),
                dict(kind="pulls", number=1110, required=False, body="背景裁剪"),
            ]
        ),
        files=[dict(path="guide.md", diff="@@ -0,0 +1 @@\n+限制说明")],
    )


def review(value="2", **changes):
    c = dict(
        source="PR",
        quote="6/6",
        version="current",
        method="构建",
        kind="docs",
        claim="说明限制",
        in_scope=True,
        status="bounded",
        gap="缺设备测试",
    )
    c.update(changes)
    r = result()
    r.update(claims=[c], recommendation="建议暂缓合入")
    r["ratings"][3].update(value=value, evidence="原判理由", details=["原判理由"])
    return r


class Decisions(TestCase):
    def test_priority(self):
        for level, partial, expected in [
            ("P0", True, "建议暂缓合入"),
            ("P1", False, "建议暂缓合入"),
            ("P2", True, "建议修改后复检"),
            ("P3", True, "需人工确认"),
            ("P3", False, "建议修改后复检"),
        ]:
            with self.subTest(level=level, partial=partial):
                self.assertEqual(
                    a.decide(
                        [finding(severity=level, category="test_gap")], {}, {}, partial
                    ),
                    expected,
                )
        self.assertEqual(
            a.decide([finding(severity="P2"), finding(severity="P0")], {}, {}, False),
            "建议暂缓合入",
        )

    def test_minor(self):
        self.assertEqual(
            a.decide(
                [finding(severity="P3", title="提示说明", category="suggestion")],
                {},
                {},
                False,
            ),
            "需人工确认",
        )
        self.assertEqual(a.decide([], {}, {}, False), "建议合入")
        self.assertEqual(a.decide([], {}, {}, True), "需人工确认")

    def test_1244_same_issue(self):
        for category in ("test_gap", "coverage"):
            item = finding(
                title="FastH3 入口缺少新参数转发回归测试",
                severity="P3",
                category=category,
            )
            self.assertEqual(a.decide([item], {}, {}, False), "建议修改后复检")

    def test_1229_recheck(self):
        key = "R1-1"
        rec = dict(open={key: "legacy"}, checks={key: dict(status="open")})
        prev = dict(risks={key: ["P3", True]})
        self.assertEqual(a.decide([], rec, prev, False), "建议修改后复检")
        self.assertEqual(rec["risks"], prev["risks"])
        rec["checks"][key]["status"] = "unknown"
        self.assertEqual(a.decide([], rec, prev, False), "需人工确认")
        self.assertEqual(rec["risks"], prev["risks"])

    def test_1182_closed(self):
        prev = dict(risks={"R1-1": ["P1", False]})
        self.assertEqual(a.decide([], dict(open={}), prev, False), "建议合入")
        rec = dict(open={"R1-1": "`x.py:12` · P2 · 检查"})
        self.assertEqual(a.decide([], rec, {}, False), "建议修改后复检")

    def test_duplicate_reason(self):
        rows = [
            dict(value="2", evidence=s, details=[s])
            for s in ("缺少测试。", "缺少测试", "轮次缺失")
        ]
        a.deduplicate(rows)
        self.assertEqual([r["value"] for r in rows], ["2", "3", "2"])

    def test_mixed_reasons(self):
        rows = [
            dict(value="2", evidence="原因", details=["原因"]),
            dict(value="2", evidence="原因", details=["另一项"]),
        ]
        a.deduplicate(rows)
        self.assertEqual(rows[1]["value"], "unknown")


class Evidence(TestCase):
    def setUp(self):
        self.data = material()
        self.answer = review()
        self.verify = Mock(return_value=dict(status="supported", reason="已有契约"))

    def audit(self, old=None):
        return a.inspect(
            self.answer, self.data, self.data, "input", "rule", old or {}, {}
        )

    def test_1302_blind_same_sources(self):
        prompts = []
        for split in (False, True):
            packet = deepcopy(self.data)
            if split:
                packet["snapshot"].update(
                    body="短预览", evidence_batches=[dict(summary="历史判断")]
                )
                packet["context"]["related"].pop()
            row = deepcopy(self.answer)
            audit = self.audit()
            ce.check(row, packet, self.verify, "auto", {}, audit, self.data)
            self.assertEqual(row["ratings"][3]["value"], "3")
            self.assertEqual(audit["review"], "documentation")
            prompts.append(self.verify.call_args.args[0])
        self.assertEqual(prompts[0], prompts[1])
        self.assertIn("已记录限制", prompts[0])
        self.assertIn("验收范围", prompts[0])
        for excluded in ("原判理由", "背景裁剪", "历史判断", "缺设备测试"):
            self.assertNotIn(excluded, prompts[0])
        self.assertEqual(self.verify.call_count, 2)

    def test_policy_levels(self):
        self.data["files"][0]["path"] = "x.py"
        for v, status, reason in [
            ("0", "absent", "zero"),
            ("1", "material", "material"),
            ("2", "supported", "unlinked"),
            ("2", "bounded", ""),
            ("3", "material", "conflict"),
            ("NA", "supported", "conflict"),
            ("unknown", "bounded", ""),
        ]:
            with self.subTest(v=v, status=status):
                self.answer = review(v, status=status)
                self.assertEqual(
                    a.dispute(self.answer, self.data, self.audit()), reason
                )

    def test_offset(self):
        self.assertEqual(self.audit()["claims"][0]["offset"], 3)
        self.data["snapshot"]["body"] += " 6/6"
        self.assertEqual(self.audit()["claims"][0]["offset"], -1)
        self.answer = review(quote="伪造")
        self.assertEqual(self.audit()["claims"][0]["offset"], -1)

    def test_drift(self):
        old = dict(assessment=dict(snapshot=self.audit()["snapshot"], claim="3"))
        self.assertEqual(a.dispute(self.answer, self.data, self.audit(old)), "changed")
        self.data["snapshot"]["body"] += "new"
        self.assertFalse(self.audit(old)["drift"])

    def test_budget(self):
        audit = self.audit()
        ce.check(self.answer, self.data, self.verify, "auto", {}, audit, self.data, 1)
        self.verify.assert_not_called()
        self.assertEqual(self.answer["ratings"][3]["value"], "unknown")

    def test_no_extra_call(self):
        self.answer = review("3", gap="", status="supported")
        ce.check(
            self.answer, self.data, self.verify, "auto", {}, self.audit(), self.data
        )
        self.verify.assert_not_called()

    def test_rate_limit(self):
        self.verify.side_effect = efficiency.RateLimited()
        with self.assertRaises(efficiency.RateLimited):
            ce.check(
                self.answer, self.data, self.verify, "auto", {}, self.audit(), self.data
            )

    def test_schema(self):
        schema = json.loads(Path("schema.json").read_text())
        self.assertIn("claims", schema["required"])
        props = schema["properties"]["claims"]["items"]["properties"]
        self.assertEqual(a.STATES, props["status"]["enum"])
        self.assertEqual(a.TYPES, props["kind"]["enum"])

    def test_integration(self):
        m = review_memory.Memory(Path("."), {}, ephemeral=True)
        token = review_memory.current.set(m)
        self.addCleanup(review_memory.current.reset, token)

        def invoke(prompt, path, schema):
            if schema == "route.json":
                return dict(operators=[], topics=[], uncertain=False)
            if schema == "claim.json":
                return self.verify()
            self.assertEqual(schema, "schema.json")
            return self.answer

        with patch.object(agent, "invoke", invoke):
            text = agent.review(self.data)
        self.assertTrue(text.endswith("**建议合入**"))
        self.verify.assert_called_once()
        audit = m.audit["assessment"]
        self.assertEqual(audit["raw"][3], "2")
        self.assertEqual(audit["final"][3], "3")
        self.assertEqual(audit["proposed"], "建议暂缓合入")
        self.assertEqual(m.result["assessment"]["claim"], "3")
        self.assertNotIn("原判理由", json.dumps(audit, ensure_ascii=False))

    def test_verified_scope_1242(self):
        self.data["snapshot"]["body"] = "共修改 32 个文件"
        self.data["context"]["tree_audit"] = dict(status="verified", changed=31)
        self.data["files"] = [dict(path=f"{i}.md", diff="+edit") for i in range(31)]
        audit = self.audit()
        ce.check(self.answer, self.data, self.verify, "auto", {}, audit, self.data)
        prompt = self.verify.call_args.args[0]
        scope = json.loads(prompt.splitlines()[-1])["file_scope"]
        self.assertEqual(scope["status"], "verified")
        self.assertEqual(scope["total_changed_files"], 31)
        self.assertEqual(scope["declared_files"], 32)
        self.assertEqual(len(scope["paths"]), 31)
        self.assertIn("不要求补交不存在的文件", prompt)

    def test_verify_overflow(self):
        self.data["files"].append(dict(path="big.md", diff="+" + "a" * 50000))
        self.answer = review(source="guide.md", quote="限制说明")
        audit = self.audit()
        self.verify.return_value = dict(status="absent", reason="无材料")
        ce.check(
            self.answer, self.data, self.verify, "auto", {}, audit, self.data, 6000
        )
        packet = json.loads(self.verify.call_args.args[0].splitlines()[-1])
        self.assertEqual(packet["omitted"], ["big.md"])
        self.assertEqual(packet["files"], self.data["files"][:1])
        self.assertEqual(self.answer["ratings"][3]["value"], "unknown")

    def test_sources_for_score(self):
        import reports

        db = Mock()
        db.execute.return_value = Mock(fetchone=Mock(return_value=None))
        db.execute.side_effect = [[], db.execute.return_value]
        m = review_memory.Memory(Path("."), {}, ephemeral=True)
        m.result = dict(open={}, ids={}, round=1)
        report = reports.audit(
            agent.DIMENSIONS, self.answer["ratings"], m, 90, [], True
        )
        audit = self.audit()
        a.links(audit, report["rows"])
        report["assessment"] = audit
        text = reports.score(db, "gitcode:x/y", 1, report, "new")
        self.assertIn("C1 · `PR 正文` · 字符偏移 3", text)
        self.assertEqual(
            audit["links"], [dict(deductions=["E4-1"], refs=[], claims=["C1"])]
        )

    def test_same_snapshot_vs_packet(self):
        first = self.audit()
        self.data["context"]["related"][1]["body"] = "unrelated"
        other = a.inspect(self.answer, self.data, self.data, "input2", "rule", {}, None)
        self.assertEqual(first["snapshot"], other["snapshot"])
        self.assertNotEqual(first["input"], other["input"])
        self.data["context"]["related"][0]["body"] = "required"
        self.assertNotEqual(first["snapshot"], self.audit()["snapshot"])

    def test_major_claim_holds_merge(self):
        for value in ("0", "1"):
            self.assertIn("需人工确认", agent.render(review(value), False))

    def test_repeat_detects_between_runs(self):
        from scripts import replay_pr as runner
        import hashlib

        pair = (90, ["3", "3", "3", "2", "3"], "建议合入")
        second = (*pair[:2], "需人工确认")
        with (
            patch("sys.argv", ["replay_pr", "1244", "--repeat", "2"]),
            patch.object(Path, "read_bytes", return_value=b"{}"),
            patch.dict(runner.PINS, {1244: hashlib.sha256(b"{}").hexdigest()}),
            patch.object(
                runner, "replay", side_effect=[pair, pair, second, second]
            ) as invoke,
            self.assertRaisesRegex(SystemExit, "Rating drift"),
        ):
            runner.main()
        self.assertEqual(invoke.call_count, 4)

    def test_invalid_records(self):
        for value in (
            None,
            {},
            [None],
            [{}],
            [dict(self.answer["claims"][0], in_scope="no")],
            [dict(self.answer["claims"][0], status="ok")],
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                a.validate(value)

    def test_filename_collision(self):
        self.data["files"].append(dict(path="PR", diff="+6/6"))
        first = self.audit()
        self.assertEqual(first["claims"][0]["offset"], -1)
        self.data["files"][-1]["diff"] = "+new"
        self.assertNotEqual(first["snapshot"], self.audit()["snapshot"])


class Replay(TestCase):
    def test_1110_missing_p3(self):
        from scripts import replay_pr

        record = dict(
            open={"T1-1": "deployment"},
            risks={"T1-1": ["P2", False]},
            anchors={"T1-1": ["examples/README.md", 35]},
        )
        with patch("builtins.print") as notice:
            self.assertEqual(
                replay_pr.check_findings(1110, record),
                [("P2", "examples/README.md", 35)],
            )
        self.assertIn("core_layers.py", str(notice.call_args))

    def test_1302_missing_p2(self):
        from scripts import replay_pr

        with self.assertRaisesRegex(ValueError, "high-priority"):
            replay_pr.check_findings(1302, dict(open={}))
