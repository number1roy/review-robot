import hashlib
import unittest
from unittest.mock import Mock, patch

import agent
import claim_evidence as claims
import context
import efficiency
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
        for n in (0, 5999, 6000, 6001, 8783, claims.LIMIT):
            self.assertEqual(self.head("中" * n)["body"], "中" * n)
        self.assertTrue(self.head("中" * (claims.LIMIT + 1))["body_truncated"])

    def test_markdown(self):
        tail = "## Operator Trace\n| op | ms |\n|--|--|\n| BroadcastTo | 79.973 |\n"
        prefix = "# Purpose\n" + "x" * claims.LIMIT + "\n"
        for mark in ("```", "~~~~"):
            block = f"# Test\n{mark}text\n## not a heading\n{mark}\n"
            self.assertEqual(
                self.head(prefix + block + tail)["body"], block + "\n\n" + tail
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
        self.assertTrue(related[0]["body_truncated"])
        self.assertEqual(related[0]["body"], "# 验证\n2 passed")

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
            snapshot=self.head("x" * 40000),
            files=[dict(path="x", diff="+test")],
        )
        with patch.object(agent, "invoke", return_value=result()):
            text = agent.review(data)
        self.assertIn("暂不评分", text)
        self.assertIn("验证材料未完整获取", text)
