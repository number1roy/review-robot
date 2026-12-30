"""Offline budget and thread regression through the normal review and CLI paths."""

from regression_fixtures import module_reply
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import agent
import efficiency
import planning
import review_memory
import test_v621 as fixtures
from test_v6 import result
from test_v621 import F, check


class Budget(TestCase):
    def test_large_recheck(self):
        self.large_recheck(90000)

    def test_exhausted_recheck(self):
        self.large_recheck(651338)

    def large_recheck(self, usage):
        keys = ["R1-%d" % i for i in range(1, 8)]
        previous = {"open": {k: "P2 issue" for k in keys}, "round": 1}
        memory = review_memory.Memory(
            Path("."), previous, str(uuid4()), last_input=328616
        )
        token = review_memory.current.set(memory)
        self.addCleanup(review_memory.current.reset, token)
        stats = dict(calls=0, token_budget=350000, max_model_calls=10)
        token = agent.usage.set(stats)
        self.addCleanup(agent.usage.reset, token)
        checks = [check(k, "fixed") for k in keys]
        calls = []
        sid = str(uuid4())

        def cli(cmd, **kw):
            schema = Path(cmd[cmd.index("--output-schema") + 1]).name
            calls.append(schema)
            self.assertNotIn("resume", cmd)
            if schema == "route.json":
                answer = dict(operators=[], topics=[], uncertain=False)
                used = 66214
            elif schema == "module.json":
                answer = module_reply()
                used = 55000
            elif schema == "schema.json":
                self.assertIn("R1-7", kw["input"])
                self.assertIn("third.py", kw["input"])
                answer = dict(result(), followup=checks)
                used = usage
            else:
                self.assertEqual(schema, "verify.json")
                self.assertIn("--ephemeral", cmd)
                self.assertEqual(
                    set(json.loads(kw["input"].splitlines()[-1])["items"]), set(keys)
                )
                answer = dict(checks=checks)
                used = 100000
            Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(answer))
            events = [
                dict(type="thread.started", thread_id=sid),
                dict(type="turn.completed", usage=dict(input_tokens=used)),
            ]
            return SimpleNamespace(
                returncode=0, stdout="\n".join(map(json.dumps, events))
            )

        files = [
            dict(path=p, diff="+" + "x" * 51000)
            for p in ("first.py", "second.py", "third.py")
        ]
        data = dict(
            files=files,
            head="a" * 40,
            command="recheck",
            repository="gitcode:Ascend/MindIE-SD",
        )
        with patch("agent.subprocess.run", cli), patch("agent.skill", return_value=""):
            text = agent.review(data, "/usr/bin/true")
        if usage > stats["token_budget"]:
            self.assertEqual(calls[-1],"schema.json")
            self.assertEqual(stats["blocked_stage"],"verify")
            self.assertIn("暂不评分",text)
            self.assertEqual(len(memory.result["open"]),7)
            return
        self.assertEqual(calls[-2:], ["schema.json", "verify.json"])
        self.assertEqual(stats["stages"]["verify"]["calls"], 1)
        self.assertGreater(stats["modules_skipped_budget"], 0)
        self.assertTrue(stats["session_rotated"])
        self.assertEqual(memory.sid, sid)
        # The invocation succeeded, but legacy history has no original revision proof.
        self.assertEqual(text.count("待核实"), 7)
        self.assertEqual(set(memory.result["open"]), set(keys))

    def test_limits(self):
        stats = dict(calls=1, max_model_calls=3, token_budget=350000)
        efficiency.allocate(stats, 1000, 0)
        small = stats["verify_reserve"]
        efficiency.allocate(stats, 150000, 7)
        self.assertGreater(stats["verify_reserve"], small)
        stats.update(input_tokens=300000)
        self.assertFalse(efficiency.available(stats, stage="supplement"))
        self.assertTrue(efficiency.available(stats, stage="verify"))
        self.assertFalse(efficiency.available(stats, stage="verify", estimate=50001))
        stats.update(input_tokens=900000)
        self.assertFalse(efficiency.available(stats, stage="verify"))
        stats.update(calls=3, input_tokens=0)
        self.assertFalse(efficiency.available(stats, stage="verify"))

    def test_module_scope(self):
        prompts = []

        def invoke(prompt, *args):
            prompts.append(prompt)
            return module_reply()

        packet = dict(
            verification_facts=[["a", "syntax", True], dict(request=dict(path="b"))]
        )
        planning.summarize(
            packet,
            [[dict(path=p, diff="+x")] for p in "ab"],
            [dict(path="a", ordinal=0)],
            "special",
            "",
            invoke,
            "common",
        )
        self.assertTrue(prompts[0].startswith("special"))
        self.assertTrue(prompts[1].startswith("common"))
        for i, prompt in enumerate(prompts):
            self.assertEqual(
                json.loads(prompt.splitlines()[-1])["facts"],
                [packet["verification_facts"][i]],
            )


class History(TestCase):
    setUp = fixtures.Regression.setUp
    send = fixtures.Regression.send

    def test_rotate_at_limit(self):
        self.send("review", [F], ["N1"])
        self.t.db.execute(
            "update telemetry set data=?",
            (json.dumps(dict(stages=dict(review=dict(input_tokens=100000)))),),
        )
        c = check("R1-1", "fixed")
        self.send("recheck", checks=[c], follow=[c])
        self.assertTrue(self.history["rebuilt"])
        self.assertIn("R1-1", self.history["archive"])

    def test_failures_preserve_initial(self):
        self.send("review", [F], ["N1"])
        c = check("R1-1", "fixed")
        for exc, reason in [
            (efficiency.BudgetExceeded(), "Token 预算"),
            (TimeoutError(), "超时"),
            (RuntimeError(), "执行异常"),
            ([], "缺少有效证据"),
        ]:
            body = self.send("recheck", checks=exc, follow=[c])
            self.assertIn(reason, body)
            self.assertIn("主检视初判已修复", body)
            self.assertIn("R1-1", self.history["open"])
            self.assertIsNone(self.history["score"])
            row = self.history["checks"]["R1-1"]
            self.assertEqual(row["status"], "unknown")
            self.assertEqual(row["initial"]["evidence"], c["evidence"])

    def test_independent_disagrees(self):
        self.send("review", [F], ["N1"])
        body = self.send(
            "recheck", checks=[check("R1-1", "open")], follow=[check("R1-1", "fixed")]
        )
        self.assertNotIn("初判已修复", body)
        self.assertIn("R1-1 仍存在", body)

    def test_inconclusive_verification(self):
        self.send("review", [F], ["N1"])
        body = self.send(
            "recheck",
            checks=[check("R1-1", "unknown")],
            follow=[check("R1-1", "fixed")],
        )
        self.assertIn("主检视初判已修复", body)
        self.assertIsNone(self.history["score"])
        self.assertIn("R1-1", self.history["open"])
