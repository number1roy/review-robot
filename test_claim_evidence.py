import hashlib
import json
import unittest
from unittest.mock import Mock, patch

import agent
import claim_evidence as claims
import context
import efficiency
from options import options
from platforms import Repo
from test_v6 import result


class Evidence(unittest.TestCase):
    def head(self, body):
        repo = Repo.__new__(Repo)
        repo.api = Mock(
            return_value=dict(state="open", head=dict(sha="version"), body=body)
        )
        self.assertEqual(repo.head(1), "version")
        self.assertEqual(
            repo.snapshot["description_hash"], hashlib.sha256(body.encode()).hexdigest()
        )
        return repo.snapshot

    def test_full_size_boundaries(self):
        for n in (
            0,
            5999,
            6000,
            6001,
            8783,
            32768,
            32769,
            37751,
            50000,
            100000,
            200000,
        ):
            with self.subTest(length=n):
                self.assertEqual(self.head("中" * n)["body"], "中" * n)

    def test_markdown(self):
        tail = "## Operator Trace\n| op | ms |\n|--|--|\n| BroadcastTo | 79.973 |\n"
        prefix = "# Purpose\n" + "x" * claims.PREVIEW_LIMIT + "\n"
        for mark in ("```", "~~~~"):
            block = f"# Test\n{mark}text\n## not a heading\n{mark}\n"
            self.assertEqual(
                claims.describe(prefix + block + tail)["body"], block + "\n\n" + tail
            )
            self.assertNotIn("BroadcastTo", claims.describe(tail, limit=15)["body"])

    def test_related(self):
        r = Mock(github=True, slug="a/b")
        r.api.return_value = dict(body="x" * 9000 + "\n# 验证\n2 passed")
        related = context.lookup(
            r,
            {"body": "Fixes #1"},
            dict(fetch_related_issues=True, max_related_issues=1),
        )
        self.assertEqual(related[0]["body"], r.api.return_value["body"])

    def test_1244_recheck(self):
        body = (
            "x" * 6000
            + "\n## Historical operator trace\n396054 BroadcastTo 79.973 μs\n"
        )
        data = dict(
            command="recheck",
            snapshot=self.head(body),
            files=[dict(path="file.py", diff="@@ -0,0 +1 @@\n+pass")],
        )
        original = result()
        original["ratings"][3].update(
            value="0", evidence="缺少跟踪", details=["缺少跟踪"]
        )
        with patch.object(
            agent,
            "invoke",
            side_effect=[
                original,
                dict(status="bounded", reason="已有跟踪，版本对应待补充"),
            ],
        ) as invoke:
            text = agent.review(data)
        self.assertIn("90/100", text)
        self.assertNotIn("缺少跟踪", text)
        self.assertEqual(
            [c.args[2] for c in invoke.call_args_list], ["schema.json", "claim.json"]
        )
        for c in invoke.call_args_list:
            self.assertIn("396054 BroadcastTo", c.args[0])
            self.assertNotIn("Give Claim evidence **0/3**", c.args[0])
        self.assertNotIn("缺少跟踪", invoke.call_args.args[0])

    def assess(self, response, packet=None, initial="0"):
        a = result()
        a["ratings"][3].update(
            value=initial, evidence="旧理由", details=["旧理由"], refs=["N1"]
        )
        invoke = Mock(side_effect=[response])
        stats = {}
        claims.check(a, packet or {}, invoke, "auto", stats)
        self.assertNotIn("_stage", stats)
        return a["ratings"][3], invoke

    def test_review_scale(self):
        for status, grade in (
            ("absent", "0"),
            ("contradicted", "0"),
            ("material", "1"),
            ("bounded", "2"),
            ("supported", "3"),
            ("inapplicable", "NA"),
            ("unknown", "unknown"),
        ):
            row, call = self.assess(dict(status=status, reason="补充依据"))
            self.assertEqual(row["value"], grade)
            self.assertEqual(row["refs"], ["N1"] if grade in ("0", "1", "2") else [])
            call.assert_called_once()

    def test_fail_closed(self):
        for response in (
            TimeoutError(),
            efficiency.BudgetExceeded(),
            {},
            {"status": "other", "reason": "x"},
            {"status": "absent", "reason": "x", "extra": "bad"},
            {"status": "absent", "reason": "@name"},
            {"status": "absent", "reason": ""},
        ):
            row, _ = self.assess(response)
            self.assertEqual(row["value"], "unknown")
            self.assertFalse(row["refs"])

    def test_truncation(self):
        for grade in ("0", "2", "3", "NA"):
            row, invoke = self.assess(
                {}, dict(snapshot=dict(body_truncated=True)), grade
            )
            self.assertEqual(row["value"], "unknown")
            invoke.assert_not_called()
        row, invoke = self.assess(
            {}, dict(context=dict(related=[dict(unavailable=True)]))
        )
        self.assertEqual(row["value"], "unknown")
        invoke.assert_not_called()

    def test_no_extra_call(self):
        for grade in ("1", "2", "3", "NA", "unknown"):
            row, invoke = self.assess({}, initial=grade)
            self.assertEqual(row["value"], grade)
            invoke.assert_not_called()

    def test_truncated_score(self):
        data = dict(
            command="score",
            snapshot=self.head("x" * 220000),
            files=[dict(path="x", diff="+test")],
        )
        with patch.object(agent, "invoke", return_value=result()):
            text = agent.review(data)
        self.assertIn("暂不评分", text)
        self.assertIn("验证材料未完整获取", text)

    def test_1244_fresh_actual_payload(self):
        sizes = (1214, 261, 1912, 1911, 895, 8412, 6688, 5275, 3748)
        blocks = []
        for i, size in enumerate(sizes):
            start = f"<details>\n<summary>Raw output {i}</summary>\n"
            end = "\n</details>\n"
            blocks.append(start + "x" * (size - len(start + end)) + end)
        tail = "## Raw evidence attachment\n" + "".join(blocks) + "# Limitations\n"
        body = "x" * (37750 - len(tail)) + "\n" + tail
        meta = self.head(body)
        data = dict(
            snapshot=meta, command="review fresh", files=[dict(path="x", diff="+x")]
        )
        answer = result()
        answer["ratings"][2].update(
            value="2", details=["入口测试"], evidence="入口测试"
        )
        with patch.object(agent, "invoke", return_value=answer) as invoke:
            text = agent.review(data)
        invoke.assert_called_once()
        sent = json.loads(invoke.call_args.args[0].splitlines()[-1])["pr"]["snapshot"]
        self.assertEqual(sent["body"], body)
        self.assertEqual(sent["body"].count("</details>"), 9)
        self.assertIn("93/100", text)
        self.assertNotIn("body_truncated", meta)

    def test_lossless_chunks(self):
        for n in (50000, 100000, 200000):
            body = (
                "# Header\r\n"
                + ("<details>\n```text\n# Trace\n</details>\n```\n</details>\n" * 120)
                + "测" * n
            )
            chunks = list(claims.parts(body, 36000))
            self.assertEqual("".join(chunks), body)
            self.assertTrue(all(0 < len(c) <= 36000 for c in chunks))
            self.assertEqual(len(list(claims.sections(body))), 121)

    def test_batch_success(self):
        body = "数" * 200000
        original = self.head(body)
        data = dict(
            command="score", snapshot=original, files=[dict(path="x", diff="+x")]
        )
        seen = []

        def invoke(prompt, path, schema):
            packet = json.loads(prompt.splitlines()[-1])
            if schema == "evidence_batch.json":
                self.assertEqual(packet["offset"], sum(map(len, seen)))
                seen.append(packet["text"])
                return dict(
                    status="evidence", summary="实验记录", quotes=["数数数数数数数数"]
                )
            meta = packet["pr"]["snapshot"]
            self.assertEqual(meta["reviewed_chars"], len(body))
            self.assertEqual(len(meta["evidence_batches"]), len(seen))
            self.assertNotIn("body_truncated", meta)
            return result()

        with patch.object(agent, "invoke", invoke):
            self.assertIn("100/100", agent.review(data))
        self.assertEqual("".join(seen), body)
        self.assertEqual(original["body"], body)
        self.assertNotIn("evidence_batches", original)

    def test_nonessential_batch(self):
        packet = dict(snapshot=self.head("x" * 210000))
        invoke = Mock(
            return_value=dict(status="irrelevant", summary="重复的无关日志", quotes=[])
        )
        claims.prepare(packet, "", {}, options(), None, invoke, "auto")
        self.assertNotIn("body_truncated", packet["snapshot"])
        self.assertEqual(packet["snapshot"]["reviewed_chars"], 210000)

    def test_budget_reserves_main(self):
        stats = dict(calls=1, max_model_calls=3, token_budget=350000)
        packet = dict(snapshot=self.head("x" * 210000))
        invoke = Mock()
        claims.prepare(packet, "", {}, options(), stats, invoke, "auto")
        invoke.assert_not_called()
        self.assertTrue(packet["snapshot"]["body_truncated"])
        self.assertEqual(stats["description_batches"][0]["reviewed"], 0)

    def test_batch_failures(self):
        for r in (
            dict(status="evidence", summary="invalid quote", quotes=["not in input"]),
            dict(status="unresolved", summary="unknown", quotes=[]),
            TimeoutError(),
            efficiency.BudgetExceeded(),
            {},
        ):
            packet = dict(snapshot=self.head("x" * 210000))
            invoke = (
                Mock(side_effect=r)
                if isinstance(r, Exception)
                else Mock(return_value=r)
            )
            claims.prepare(packet, "", {}, options(), None, invoke, "auto")
            self.assertTrue(packet["snapshot"]["body_truncated"])
            self.assertEqual(packet["snapshot"]["reviewed_chars"], 0)
            self.assertFalse(packet["snapshot"]["evidence_batches"])

    def test_partial_batch_failure(self):
        packet = dict(snapshot=self.head("x" * 210000))
        invoke = Mock(
            side_effect=[
                dict(status="evidence", summary="test", quotes=["xxxxxxxx"]),
                *[TimeoutError() for _ in range(5)],
            ]
        )
        claims.prepare(packet, "", {}, options(), None, invoke, "auto")
        self.assertEqual(packet["snapshot"]["reviewed_chars"], 36000)
        self.assertTrue(packet["snapshot"]["body_truncated"])
        answer = result()
        claims.check(answer, packet, invoke, "auto", None)
        self.assertEqual(answer["ratings"][3]["value"], "unknown")

    def test_keep_run_identity_before_repeated_logs(self):
        proof = "<details>\n<summary>Source tree proof</summary>\npr_head=abc1234\n</details>\n"
        logs = "# Test logs\n" + "A" * 70 + "\n"
        self.assertEqual(
            claims.describe(logs + proof, 90, claims.estimate)["body"], logs + proof
        )
        self.assertEqual(
            claims.describe(logs + proof, 55, claims.estimate)["body"], proof
        )
