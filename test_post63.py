"""Post6.3 safety regressions through review, delivery and evidence paths."""

from unittest import TestCase
from unittest.mock import Mock, patch
import json
import agent
import adjudication
import context
import planning
import test_v621
import claim_evidence
from test_context_repair import module_reply
from test_v6 import result
from test_post6 import review, material
from test_v621 import F, check


class Decisions(TestCase):
    def test_zero(self):
        v = review("0", status="absent")
        for row in v["ratings"][2:4]:
            row.update(
                value="0", evidence="没有任何测试记录", details=["没有任何测试记录"]
            )
        data = material()
        data["snapshot"]["body"] = "提升了吞吐量"

        def run(p, path, schema):
            if schema == "route.json":
                return dict(operators=[], topics=[], uncertain=False)
            if schema in ("claim.json", "claim_proof.json"):
                return dict(status="absent", reason="没有任何测试记录")
            return v

        with patch.object(agent, "invoke", run):
            text = agent.review(data)
        self.assertIn("| 声明证据 | 30% | 0/3 |", text)
        self.assertNotIn("建议合入", text)
        self.assertEqual(text.count("没有任何测试记录"), 1)

    def test_upgrade(self):
        r = test_v621.Regression()
        r.setUp()
        self.addCleanup(r.doCleanups)
        r.send("review", [dict(F, severity="P2")], ["N1"], [check("N1", "open")])
        reply = r.send(
            "recheck",
            [dict(F, severity="P1")],
            ["N1"],
            [check("N1", "open"), check("R1-1", "open")],
            [check("R1-1", "open")],
        )
        self.assertIn("P2 → P1", reply)
        self.assertEqual(r.history["checks"]["R1-1"]["severity_change"], ["P2", "P1"])
        self.assertEqual(r.history["risks"], {"R1-1": ["P1", False]})
        self.assertIn("P1", r.history["open"]["R1-1"])
        self.assertEqual(r.report["assessment"]["verdict"], "建议暂缓合入")

    def test_invalid_source(self):
        data = material()
        v = review(
            "3",
            status="supported",
            source="issues/999",
            quote="实测加速 2 倍",
            gap="",
            kind="performance",
        )

        def invoke(p, path, schema):
            if schema == "route.json":
                return dict(operators=[], topics=[], uncertain=False)
            if schema == "schema.json":
                return v
            return dict(status="supported", reason="已有实验")

        with patch.object(agent, "invoke", invoke):
            text = agent.review(data)
        self.assertIn("暂不评分", text)

    def test_github_tree(self):
        commit = "a" * 40
        tree = "b" * 40
        repo = Mock(github=True)

        def api(route, **kw):
            if route == "/git/commits/" + commit:
                return dict(sha=commit, tree=dict(sha=tree))
            return dict(sha=tree, truncated=False, tree=[])

        repo.api.side_effect = api
        self.assertEqual(context.tree(repo, commit), ({}, True))
        self.assertEqual(context.pinned_files(repo, commit), {})
        self.assertEqual(repo.api.call_args.args[0], "/git/trees/" + tree)

    def example(self):
        return dict(
            path="examples/check.py",
            diff="@@ -0,0 +1,4 @@\n+def check(x):\n+    a,b,c=op(\n+        x,x,x)\n+    assert a == b",
        )

    def test_repeated_inputs(self):
        hints = planning.example_checks([self.example()])
        self.assertEqual(
            hints,
            [dict(path="examples/check.py", line=3, argument="x", assertions=[4])],
        )

    def test_overlap(self):
        self.assertEqual(adjudication.locate("aaaa", "aaa"), -1)

    def test_example_pipeline(self):
        data = material()
        data["files"] = [self.example(), dict(path="guide.md", diff="+ok")]
        modules = []
        final = []

        def invoke(prompt, path, schema):
            if schema == "route.json":
                return dict(operators=[], uncertain=False, topics=[])
            obj = json.loads(prompt.splitlines()[-1])
            if schema == "module.json":
                modules.append(obj.get("example_checks", []))
                return module_reply()
            self.assertEqual(schema, "schema.json")
            final.extend(obj["pr"].get("example_checks", []))
            return result()

        with (
            patch.object(agent, "invoke", invoke),
            patch.object(planning, "groups", return_value=[[f] for f in data["files"]]),
        ):
            text = agent.review(data)
        self.assertTrue(final)
        self.assertEqual(modules, [final, []])
        self.assertIn("100/100", text)

    def test_example_negative_controls(self):
        file = self.example()
        for f in (
            dict(file, path="lib/check.py"),
            dict(file, diff=file["diff"].replace("x,x,x", "x,y,z")),
            dict(file, diff=file["diff"].replace("assert a == b", "return a")),
            dict(file, diff=file["diff"].replace("1,4", "2,4")),
            dict(file, diff=file["diff"].replace("op(", "op((")),
        ):
            self.assertFalse(planning.example_checks([f]))

    def test_bad_github_commit(self):
        for obj in [
            dict(sha="c" * 40, tree=dict(sha="b" * 40)),
            dict(sha="a" * 40, tree=dict(sha="bad")),
            {},
        ]:
            repo = Mock(github=True)
            repo.api.return_value = obj
            self.assertEqual(context.tree(repo, "a" * 40), ({}, False))
            self.assertEqual(repo.api.call_count, 1)

    def test_github_mismatched_tree(self):
        for sha, truncated in [("a" * 40, False), ("b" * 40, True)]:
            repo = Mock(github=True)
            repo.api.side_effect = [
                dict(sha="a" * 40, tree=dict(sha="b" * 40)),
                dict(sha=sha, tree=[], truncated=truncated),
            ]
            with self.assertRaises(ValueError):
                context.pinned_files(repo, "a" * 40)

    def test_gitcode_does_not_resolve_commit(self):
        repo = Mock(github=False)
        repo.api.return_value = dict(sha="a" * 40, tree=[], truncated=False)
        self.assertEqual(context.pinned_files(repo, "a" * 40), {})
        repo.api.assert_called_once_with(
            "/git/trees/" + "a" * 40, recursive="1", per_page=100, page=1
        )

    def test_corrected_citations(self):
        good = dict(id="C1", source="PR", quote="本次实测8/8", version="current")
        for proofs, expected in [
            ([good], "3"),
            ([dict(good, version="historical")], "unknown"),
            ([dict(good, id="C2")], "unknown"),
            ([good, good], "unknown"),
            ([dict(good, quote="不存在")], "unknown"),
            ([dict(good, source="pulls/1110", quote="背景裁剪")], "unknown"),
        ]:
            with self.subTest(proofs=proofs):
                data = material()
                data["snapshot"]["body"] += "本次实测8/8。"
                answer = review("3", status="supported", gap="", version="historical")
                audit = adjudication.inspect(answer, data, data, "p", "r", {}, None)
                invoke = Mock(
                    return_value=dict(
                        status="supported", reason="已证实", proofs=proofs
                    )
                )
                claim_evidence.check(answer, data, invoke, "auto", {}, audit, data)
                self.assertEqual(answer["ratings"][3]["value"], expected)
                invoke.assert_called_once()
                self.assertEqual(invoke.call_args.args[2], "claim_proof.json")
                self.assertNotIn("原判理由", invoke.call_args.args[0])

    def test_unconfirmed_upgrade(self):
        r = test_v621.Regression()
        r.setUp()
        self.addCleanup(r.doCleanups)
        r.send("review", [F], ["N1"], [check("N1", "open")])
        body = r.send(
            "recheck",
            [dict(F, severity="P1")],
            ["N1"],
            [check("N1", "unknown")],
            [check("R1-1", "open")],
        )
        self.assertEqual(r.history["checks"]["R1-1"]["status"], "unknown")
        self.assertEqual(r.history["risks"]["R1-1"][0], "P2")
        self.assertIn("需人工确认", body)
        self.assertIn("暂不评分", body)

    def test_downgrade_and_followup(self):
        r = test_v621.Regression()
        r.setUp()
        self.addCleanup(r.doCleanups)
        r.send("review", [dict(F, severity="P1")], ["N1"], [check("N1", "open")])
        r.send(
            "recheck",
            [F],
            ["N1"],
            [check("R1-1", "open"), check("N1", "open")],
            [check("R1-1", "open")],
        )
        self.assertEqual(r.history["risks"]["R1-1"][0], "P2")
        self.assertIn(
            "建议修改后复检",
            r.send("recheck", [], ["R1-1"], [], [check("R1-1", "open")]),
        )
        self.assertEqual(r.history["risks"]["R1-1"][0], "P2")

    def test_major_independent_reasons(self):
        rows = result()["ratings"]
        rows[2].update(value="0", evidence="缺少复现", details=["缺少复现"])
        rows[3].update(
            value="1", evidence="缺少复现", details=["缺少复现", "缺少对照组"]
        )
        adjudication.deduplicate(rows, dict(review_result="material"))
        self.assertEqual((rows[2]["value"], rows[3]["value"]), ("unknown", "1"))

    def test_shared_finding_forces_check(self):
        import quality_gate

        answer = review("0", gap="无性能数据", status="absent")
        answer["ratings"][1].update(
            value="2", refs=["N1"], evidence="wrong result", details=["wrong result"]
        )
        answer["ratings"][3].update(refs=["N1"])
        quality_gate.grade(answer, {"N1": "N1"}, {}, set())
        self.assertEqual(answer["ratings"][3]["value"], "0")
        self.assertEqual(answer["ratings"][3]["refs"], ["N1"])
        data = material()
        audit = adjudication.inspect(answer, data, data, "p", "r", {}, None)
        invoke = Mock(return_value=dict(status="absent", reason="无性能数据"))
        claim_evidence.check(answer, data, invoke, "auto", {}, audit, data)
        invoke.assert_called_once()
        self.assertEqual(answer["ratings"][3]["value"], "0")

    def test_historical_proof_link(self):
        data = material()
        data["snapshot"]["body"] = "旧版 6/6。当前仅修改注释，计算和断言与旧版一致。"
        proof = dict(
            id="C1",
            version="historical",
            quote="6/6",
            source="PR",
            applicability="计算和断言与旧版一致",
        )
        inv = dict(data, related=[])
        anchored = adjudication.verify_proofs(inv, [proof], ["C1"])
        self.assertEqual(
            anchored["C1"]["applicability"]["offset"],
            data["snapshot"]["body"].index("计算"),
        )
        for text in ("", "6/6", "当前和历史测试条件一致"):
            with self.assertRaises(ValueError):
                adjudication.verify_proofs(
                    inv, [dict(proof, applicability=text)], ["C1"]
                )

        # The absent relation must also be rejected when the measurement
        # belongs to a separate document and offsets cannot overlap.
        inv["related"] = [dict(kind="issues", number=658, body="旧版 6/6")]
        with self.assertRaises(ValueError):
            adjudication.verify_proofs(
                inv,
                [dict(proof, source="issues/658", applicability="当前和历史测试条件一致")],
                ["C1"],
            )

    def test_constant_branch_hint(self):
        diff = "@@ -0,0 +1,4 @@\n+def run(x):\n+    v=torch.ones_like(x)\n+    out=op(x,v)\n+    torch.testing.assert_close(out,2*v.cpu())"
        f = dict(path="examples/attention.py", diff=diff)
        self.assertEqual(
            planning.example_checks([f]),
            [dict(path=f["path"], constant="v", line=4, assertions=[4])],
        )
        for other in (
            diff.replace("ones_like", "randn_like"),
            diff.replace("2*v", "1*v"),
            diff.replace("2*v", "2*x"),
        ):
            self.assertFalse(planning.example_checks([dict(f, diff=other)]))

    def test_proof_ids(self):
        data = material()
        data["snapshot"]["body"] = (
            "专项实验结果 6/6。\r\n前一版本仅注释不同，计算与当前版本一致。"
        )
        answer = review("3", status="supported", gap="", version="historical")
        audit = adjudication.inspect(answer, data, data, "p", "r", {}, None)

        def verify(prompt, path, schema):
            packet = json.loads(prompt.splitlines()[-1])
            self.assertEqual(packet["proof_anchors"]["C1"]["quote"], "6/6")
            self.assertIn("计算与当前版本一致", packet["proof_anchors"]["V1"]["quote"])
            return dict(
                status="supported",
                reason="版本等价",
                proofs=[
                    dict(
                        id="C1",
                        source="PR",
                        quote="C1",
                        version="historical",
                        applicability="V1",
                    )
                ],
            )

        claim_evidence.check(answer, data, verify, "auto", {}, audit, data)
        self.assertEqual(answer["ratings"][3]["value"], "3")
        self.assertEqual(
            audit["proofs"]["C1"]["offset"], data["snapshot"]["body"].index("6/6")
        )
        self.assertEqual(
            audit["proofs"]["C1"]["applicability"]["offset"],
            data["snapshot"]["body"].index("前一版本"),
        )

    def test_misbound_proof_ids(self):
        payload = dict(snapshot=dict(body="6/6\n版本之间只修改了注释。"), related=[])
        payload["proof_anchors"] = dict(
            C1=dict(source="PR", quote="6/6"),
            V1=dict(source="PR", quote="版本之间只修改了注释。"),
        )
        proof = dict(
            id="C1", source="PR", quote="C1", version="historical", applicability="V1"
        )
        for extra in (
            dict(source="issues/7"),
            dict(quote="C2"),
            dict(applicability="V2"),
        ):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                adjudication.verify_proofs(payload, [dict(proof, **extra)], ["C1"])
        payload["snapshot"]["body"] = "6/6 6/6\n版本之间只修改了注释。"
        with self.assertRaises(ValueError):
            adjudication.verify_proofs(payload, [proof], ["C1"])
