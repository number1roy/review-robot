"""Exercise real scoring, queue and delivery code without platform or model access."""

import json
from unittest import TestCase
from unittest.mock import Mock, patch

import agent
import claim_evidence as claims
import context
from options import options
from test_scheduler import Fake
from test_v6 import result
from twin import Twin


class EvidenceGuards(TestCase):
    def prepare(self, body, invoke):
        packet = dict(snapshot=dict(body=body))
        claims.prepare(packet, "", {}, options(), None, invoke, "auto")
        return packet["snapshot"]

    def test_no_silent_fail(self):
        body = "## 原始样本\n" + "测" * 100000 + "\n关键验收 FAIL"
        for response in [
            dict(status="irrelevant", summary="无关日志", quotes=[]),
            dict(status="evidence", summary="验收通过", quotes=["测"]),
        ]:

            def invoke(prompt, path, schema):
                return response if schema == "evidence_batch.json" else result()

            with patch.object(agent, "invoke", invoke):
                text = agent.review(
                    dict(
                        command="score",
                        snapshot=dict(body=body),
                        files=[dict(path="x", diff="+x")],
                    )
                )
            self.assertIn("暂不评分", text)

    def test_sources_and_header_survive_multiple_batches(self):
        body = (
            "## 旧版本\n| name | ms |\n|---|---|\n" + "测" * 100000 + "\n关键验收 FAIL"
        )

        def invoke(prompt, path, schema):
            chunk = json.loads(prompt.splitlines()[-1])["text"]
            return dict(status="evidence", summary="仅记录", quotes=[chunk[:8]])

        meta = self.prepare(body, invoke)
        self.assertNotIn("body_truncated", meta)
        last = meta["evidence_batches"][-1]
        self.assertEqual(last["heading"], "## 旧版本")
        self.assertIn("ms", last["table_header"])
        row = next(r for r in last["sources"] if "FAIL" in r["text"])
        self.assertTrue(body.startswith(row["text"], row["offset"]))
        self.assertEqual(last["end"], len(body))

    def test_csv_rounds_distinguish_samples_and_trials(self):
        body = (
            '10 轮对照\nshape,round,calls\n"a,b",0,25\nx,0,25\nbad\nx,1,25\n'
            "Round,Time\n2,11\n4,12\n\nrounding,ms\n0,12\n"
        )
        self.assertEqual(
            claims.round_tables(body),
            [
                dict(header_line=2, rows=2, distinct_rounds=1, first_ids=[0]),
                dict(header_line=7, rows=2, distinct_rounds=2, first_ids=[2, 4]),
            ],
        )
        self.assertFalse(claims.round_tables("round,round\n0,1\nround,time\ninvalid,2"))

    def test_csv_rounds_match_full_and_batched(self):
        body = "报告执行 10 轮 ABBA\nshape,round,calls\n" + "a,0,25\n" * 16
        full = self.prepare(body, Mock())
        batch = self.prepare(
            body + "测" * 100000,
            Mock(return_value=dict(status="irrelevant", summary="日志", quotes=[])),
        )
        self.assertEqual(full["round_tables"], batch["round_tables"])
        self.assertEqual(batch["round_tables"][0]["rows"], 16)
        self.assertEqual(batch["round_tables"][0]["first_ids"], [0])

    def test_dense_table_preserves_negative_tail(self):
        body = (
            "| baseline | actual |\n" + "| 20 ms | 11 ms |\n" * 500 + "| 20 ms | FAIL |"
        )
        rows = claims.source_rows(body, 0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["text"], body)

    def test_transient_retry_and_rate_limit(self):
        body = "测" * 100000
        good = dict(status="evidence", summary="记录", quotes=["测" * 8])
        call = Mock(side_effect=[RuntimeError(), good, good, good])
        self.assertEqual(self.prepare(body, call)["reviewed_chars"], len(body))
        self.assertEqual(call.call_count, 4)
        call = Mock(side_effect=RuntimeError("CLI failed"))
        self.assertTrue(self.prepare(body, call)["body_truncated"])
        self.assertEqual(call.call_count, 2)
        call = Mock(side_effect=agent.RateLimited())
        with self.assertRaises(agent.RateLimited):
            self.prepare(body, call)
        call.assert_called_once()

    def test_related_priority_and_gating(self):
        repo = Mock(github=True, slug="a/b")
        repo.api.return_value = dict(body="旧讨论" * 80000)
        refs = context.lookup(repo, dict(body="背景 #1\n验收标准 #2"), options())
        self.assertEqual(
            [(r["number"], r["required"]) for r in refs], [(2, True), (1, False)]
        )
        for r in refs:
            packet = dict(snapshot=dict(body="验证通过"), context=dict(related=[r]))
            invoke = Mock(
                return_value=dict(status="unresolved", summary="缺失", quotes=[])
            )
            claims.prepare(packet, "", {}, options(), None, invoke, "auto")
            self.assertEqual(invoke.call_count, int(r["required"]))
            for value in ["NA", "3", "2"]:
                answer = result()
                answer["ratings"][3]["value"] = value
                claims.check(answer, packet, invoke, "auto", None)
                self.assertEqual(
                    answer["ratings"][3]["value"], "unknown" if r["required"] else value
                )

    def test_large_diff_reserves_evidence(self):
        files = [
            dict(path=str(i) + ".md", diff="@@ -0,0 +1 @@\n+" + "测" * 30000)
            for i in range(3)
        ]

        def invoke(prompt, path, schema):
            self.assertLessEqual(
                len(prompt.encode()), 2 * options()["session_input_limit"]
            )
            if schema == "module.json":
                return dict(gap="", findings=[], contracts=[])
            pr = json.loads(prompt.splitlines()[-1])["pr"]
            self.assertEqual(pr["snapshot"]["body"], "本轮验收通过")
            self.assertTrue(pr["module_only"])
            self.assertFalse(pr["unread_files"])
            self.assertEqual(len(pr["files"]) + len(pr["module_only"]), 3)
            return result()

        with patch.object(agent, "invoke", invoke):
            text = agent.review(
                dict(files=files, snapshot=dict(body="本轮验收通过"), command="score")
            )
        self.assertIn("100/100", text)
        self.assertEqual(len(files), 3)

    def test_unread_file_blocks_grade(self):
        with patch.object(agent, "invoke", return_value=result()):
            text = agent.review(
                dict(
                    files=[dict(path="big.md", diff="+" + "测" * 100000)],
                    snapshot=dict(body="本轮验收通过"),
                    command="score",
                )
            )
        self.assertIn("暂不评分", text)
        self.assertIn("1 个文件未覆盖", text)


class Delivery(TestCase):
    def setUp(self):
        self.repo = Fake()
        self.body = "A"

        def head(n):
            self.repo.snapshot = dict(base="base", title="title", body=self.body)
            return "old"

        self.repo.head = head
        self.repo.post = Mock()
        self.t = Twin(":memory:", "bot", True, agent.review)
        self.addCleanup(self.t.db.close)

    def send(self, cmd):
        self.repo.requests.append((1244, cmd))
        self.t.poll(self.repo)
        self.t.drain(self.repo)

    def test_rebuild_before_post_and_dedup(self):
        def run(data):
            self.body = "B" if self.body == "A" else self.body
            return "review of " + data["snapshot"]["body"]

        self.t.run = Mock(side_effect=run)
        self.send("review")
        self.repo.post.assert_called_once()
        self.assertIn("review of B", self.repo.post.call_args.args[1])
        self.send("review")
        self.assertEqual(self.t.run.call_count, 2)
        self.body = "C"
        self.send("review")
        self.assertIn("review of C", self.repo.post.call_args.args[1])
        self.assertEqual(self.t.run.call_count, 3)

    def test_changed_dependency_rebuilds(self):
        self.body = "Fixes #7"
        self.repo.github = True
        self.repo.slug = "a/b"
        self.repo.api = Mock(return_value=dict(body="old"))

        def run(data):
            self.repo.api.return_value = dict(body="new")
            return data["context"]["related"][0]["body"]

        self.t.run = Mock(side_effect=run)
        self.send("review")
        self.assertEqual(self.t.run.call_count, 2)
        self.repo.post.assert_called_once()
        self.assertTrue(self.repo.post.call_args.args[1].startswith("new"))

    def test_retry_does_not_post_stale_answer(self):
        self.t.run = Mock(return_value="outdated")
        self.repo.post.side_effect = TimeoutError()
        self.send("review")
        self.body = "B"
        self.t.db.execute("update tasks set ready=0")
        self.t.db.commit()
        self.t.drain(self.repo)
        self.repo.post.assert_called_once()
        self.assertEqual(
            self.t.db.execute("select status from tasks").fetchone()[0], "stale"
        )

    def test_partial_score_can_recover(self):
        self.body = "测" * 100000
        calls = []

        def invoke(prompt, path, schema):
            calls.append(schema)
            if schema == "route.json":
                return dict(operators=[], topics=[], uncertain=False)
            if schema == "evidence_batch.json":
                if calls.count(schema) == 1:
                    raise TimeoutError()
                return dict(status="evidence", summary="记录", quotes=["测" * 8])
            return result()

        with patch.object(agent, "invoke", invoke):
            self.send("score")
            self.assertIn("暂不评分", self.repo.post.call_args.args[1])
            self.send("score")
            self.assertIn("100/100", self.repo.post.call_args.args[1])
            self.send("score")
            self.assertEqual(calls.count("schema.json"), 2)
