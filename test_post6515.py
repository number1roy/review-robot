"""Regression tests for release-blocking review decisions."""
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

import agent
import context
import efficiency
import quality_gate
import review_memory
import source_budget
from options import options
from test_inline import DIFF
from test_v6 import HEAD, finding, result
from verification.engine import Engine

OLD = "b" * 40


class Verification(TestCase):
    def review(self, response, rated=False):
        memory = review_memory.Memory(Path("."), {}, opts=options())
        self.addCleanup(review_memory.current.reset, review_memory.current.set(memory))
        self.addCleanup(agent.usage.reset, agent.usage.set(None))
        data = dict(head=HEAD, command="review", pr=1, repository="gitcode:org/project",
                    files=[dict(path="kernel.py", diff=DIFF)], context={}, snapshot={}, skipped=0)
        verify = Mock(side_effect=response) if isinstance(response, Exception) else Mock(return_value=response)

        def invoke(prompt, path, schema):
            if schema == "route.json":
                return dict(operators=[], topics=[], uncertain=False)
            if schema == "schema.json":
                answer = result(finding(severity="P2", verification_required=False))
                answer["ratings"][3]["value"] = "NA"
                if rated:
                    answer["ratings"][1].update(value="2", refs=["N1"], evidence="bad input",
                                                details=["bad input"])
                return answer
            self.assertEqual(schema, "verify.json")
            return verify()

        with patch.object(agent, "invoke", invoke):
            text = agent.review(data)
        self.assertTrue(verify.called)
        return text, memory

    def test_no_verdict(self):
        unknown = dict(id="N1", status="unknown", chain="missing", evidence="missing")
        for response in (efficiency.BudgetExceeded("limit"), TimeoutError(), dict(checks=[]),
                         dict(checks=[unknown]), dict(checks=[unknown, unknown])):
            for rated in (False, True):
                with self.subTest(response=response, rated=rated):
                    text, memory = self.review(response, rated)
                    self.assertTrue(memory.result["partial"])
                    self.assertIsNone(memory.audit["points"])
                    self.assertIn("暂不评分", text)
                    self.assertIn("需人工确认", text)
                    self.assertFalse(memory.inline_plan)

    def test_refuted_is_not_unverified(self):
        check = dict(id="N1", status="false_positive", chain="refuted", evidence="guarded",
                     counterexample="already protected", local_relation="none",
                     citations=[dict(path="kernel.py", line=4, code="more()")])
        text, memory = self.review(dict(checks=[check]))
        self.assertFalse(memory.result["partial"])
        self.assertEqual(memory.audit["points"], 100)
        self.assertIn("建议合入", text)

    def test_manual_counterexample_survives(self):
        data = dict(files=[dict(path="kernel.py", diff=DIFF)], head=HEAD,
                    command="review fresh", snapshot=dict(base="base"))
        engine = Engine(data, options())
        answer = result(finding(severity="P2"))
        quality_gate.apply(answer, data, {}, engine, Mock(), "auto", {}, [])
        key = "R1-1"
        previous = dict(roots={answer["roots"]["1"]:key},
                        manual={key:dict(status="false_positive", head=OLD, base="base",
                                         evidence="upstream compensation")})
        invoke = Mock(return_value=dict(checks=[]))
        answer = result(finding(severity="P2", verification_required=False))
        quality_gate.apply(answer, data, previous, engine, invoke, "auto", dict(data), [])
        self.assertTrue(invoke.called)
        for call in invoke.call_args_list:
            item = json.loads(call.args[0].splitlines()[-1])["items"]["N1"]
            self.assertEqual(item["prior_counterexample"], "upstream compensation")
            self.assertEqual(item["prior_issue_id"], key)
            self.assertEqual(item["prior_head"], OLD)
            self.assertIn("verification_required", item)


class History(TestCase):
    guard = "if not x: return 0"

    def test_same_text_different_function(self):
        prior = "def other(x):\n    if not x: return 0\n    return 1/x\ndef target(x):\n    return 1/x"
        current = prior.replace("def target(x):", "def target(x):\n    if not x: return 0")
        previous = dict(head=OLD, open={"R1-1":"P2 missing guard"}, first_seen={"R1-1":OLD})
        data = dict(head=HEAD, command="recheck", snapshot={},
                    files=[dict(path="kernel.py", diff="@@ -4,2 +4,3 @@\n def target(x):\n"
                                "+    if not x: return 0\n     return 1/x")])
        with patch.object(context, "tree", return_value=({"kernel.py":"100644"}, True)), \
             patch.object(context, "read", side_effect=lambda repo,p,ref,limit: {HEAD:current,OLD:prior}[ref]):
            data["context"] = context.collect(Mock(github=False), data, options(), previous, [])
            packet = {k:v for k,v in data.items() if not k.startswith("_")}
            for status, expected in (("fixed", "fixed"), ("false_positive", "unknown")):
                check = dict(id="R1-1", status=status, evidence="target guarded", chain="direct",
                             citations=[dict(path="kernel.py", line=5, code=self.guard)])
                answer = dict(result(), followup=[check])
                quality_gate.apply(answer, data, previous, Engine(data, options()),
                                   Mock(return_value=dict(checks=[check])), "auto", packet, [])
                memory = review_memory.Memory(Path("."), previous)
                memory.record(data, answer, None, [], answer["partial"])
                self.assertEqual(memory.result["checks"]["R1-1"]["status"], expected)
                self.assertEqual("R1-1" in memory.result["open"], expected == "unknown")

    def test_scope_and_ambiguity(self):
        body = "class A:\n    def run(self,x):\n        if not x: return 0\n"
        for previous, expected in [(body, True), ("# moved\n"+body, True), (body+body, None),
                                   (body.replace("A:", "B:"), None), ("def broken(", None),
                                   (body.replace("        if", "        if flag:\n            if"), None),
                                   (body+"        if not x: return 0\n", None)]:
            with self.subTest(previous=previous):
                self.assertIs(source_budget.compare_citation("a.py", previous, body, 3, self.guard), expected)
        self.assertIsNone(source_budget.compare_citation("a.py", body, body, 2, self.guard))
        self.assertIsNone(source_budget.compare_citation("a.cpp", "a(){\ncheck();", "b(){\ncheck();", 2, "check();"))
