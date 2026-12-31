"""Cross-stage regressions derived from #1317 and #1318 with unrelated APIs."""
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

import agent
import context
import contract_review as cr
import efficiency
import planning
import quality_gate
import review_memory
from options import options
from regression_fixtures import module_reply
from test_v6 import HEAD, finding, result


def change(path, line, code):
    return dict(path=path, diff=f"@@ -{line} +{line} @@\n-old\n+{code}\n", modified=True)


class Contracts(TestCase):
    def setUp(self):
        self.path = "codec/formats.py"
        self.raw = {self.path: "TABLE = {'zip': 1, 'tar': 2}\ndef resolve(fmt):\n    return TABLE[fmt]\n"}
        self.files = {self.path: change(self.path, 1, self.raw[self.path].splitlines()[0])}
        self.repo = {
            "codec/export.py": "from .formats import resolve as pick\nfrom .policy import allow\n"
                               "def export(fmt):\n    allow(fmt)\n    return pick(fmt)\n",
            "codec/policy.py": "def allow(fmt):\n    if fmt != 'zip': raise ValueError()\n",
            "tests/test_formats_legacy.py": "from codec import resolve\ndef test_invalid():\n    resolve('bad')\n",
        }

    def plan(self, limit=20000):
        return cr.discover(self.files, self.raw, dict.fromkeys(self.repo, "100644"),
                           lambda p, ref:self.repo[p] if ref == HEAD else None, HEAD, limit)

    def test_registry_reaches_guard_and_prior_test(self):
        rows = self.plan()["evidence"]
        self.assertEqual({x["role"] for x in rows},{"caller","definition","test_candidate"})
        self.assertTrue(any("if fmt !=" in x["text"] for x in rows))
        self.assertTrue(any("return pick(fmt)" in x["text"] for x in rows))
        self.assertTrue(all(x["ref"] == HEAD for x in rows))
        self.assertFalse(self.plan(299))

    def test_shadowed_alias_and_unreadable_links(self):
        self.repo["codec/export.py"] = self.repo["codec/export.py"].replace("export(fmt)", "export(fmt, pick)")
        self.assertEqual([x["role"] for x in self.plan()["evidence"]], ["test_candidate"])
        self.repo["codec/export.py"] = "bad syntax!"
        self.assertEqual(len(self.plan()["evidence"]),1)
        self.raw[self.path] = "TABLE = {'zip':1}\ndef resolve(fmt): return fmt"
        self.assertIsNone(self.plan())

    def test_stage_and_backend(self):
        self.raw = {"a.py":"def prepare(k):\n    if k == 'wide': return 32\n",
                    "b.py":"from driver import pack\ndef send(k):\n    if k != 64: return pack(k)\n"}
        self.files = {p:change(p,len(t.splitlines()),t.splitlines()[-1]) for p,t in self.raw.items()}
        self.repo = {"driver.py":"def pack(k):\n    assert k == 64\n"}
        self.assertEqual(self.plan()["evidence"][0]["path"], "driver.py")
        self.raw.pop("b.py")
        self.assertIsNone(self.plan())

    def test_new_mode_against_documented_consumer(self):
        self.raw = {"parse.py": "def accept(level):\n    if level not in (3, 9): raise ValueError()\n",
                    "encode.py": 'def send(level):\n    """level: hardware requires 3"""\n    if level > 0: return level\n'}
        self.files = {p:change(p,len(t.splitlines()),t.splitlines()[-1]) for p,t in self.raw.items()}
        self.assertTrue(self.plan()["evidence"])
        lead = self.plan()["evidence"][0]
        self.assertEqual(lead["checks"], [("parse.py", 2)])
        self.assertEqual((lead["consumer"],lead["start"]),("send",2))
        self.raw["encode.py"] = self.raw["encode.py"].replace("level","width")
        self.assertFalse(self.plan()["evidence"])

    def test_duplicate_requires_shared_proof_and_verdict(self):
        citation = dict(path="src.py",line=7,code="run(x)")
        candidates = {k:(dict(path="src.py"),) for k in ("N1","S1")}
        verdicts = {k:dict(status="open",citations=[citation],same_as="") for k in candidates}
        def duplicate():
            return quality_gate.same_contract_issue("S1","N1",verdicts,candidates)
        self.assertFalse(duplicate())
        verdicts["S1"]["same_as"]="N1"
        self.assertTrue(duplicate())
        candidates["S2"] = candidates["N1"]
        verdicts["S2"] = dict(verdicts["S1"])
        self.assertTrue(quality_gate.same_contract_issue("S1","S2",verdicts,candidates))
        verdicts["S2"]["same_as"] = ""
        self.assertFalse(quality_gate.same_contract_issue("S1","S2",verdicts,candidates))
        verdicts["S1"]["status"]="unknown"
        self.assertFalse(duplicate())
        verdicts["S1"].update(status="open",citations=[dict(citation,line=8)])
        self.assertFalse(duplicate())

    def test_exact_neighbor_only_for_open_contract_challenges(self):
        code = "target=selected_format,"
        row = dict(path="entry.py", line=2, code=code)
        packet = dict(head=HEAD, files=[], contract_evidence=[],
                      context=dict(head={"entry.py":"run(\n  key,\n  "+code+"\n)"}))
        def challenge(status):
            checks = [dict(id="N1", status=status, evidence="ok", citations=[row])]
            return quality_gate.verify({"N1":{}}, packet, [], lambda *_: dict(checks=checks), ".")["N1"]["citations"][0]
        self.assertEqual(challenge("open")["line"],3)
        self.assertEqual(challenge("false_positive"),row)
        for bad in [dict(row,line=1),dict(row,code=code[:-1]),dict(row,path="other.py")]:
            self.assertEqual(quality_gate.locate_quote(bad,packet),bad)
        packet["context"]["head"]["entry.py"] += "\n"+code
        self.assertEqual(challenge("open"),row)

    def test_consecutive_quotes_require_consistent_unique_offset(self):
        code = ["open_stream(stream_type)", "check_header(stream_type)"]
        rows = [dict(path="io.py",line=i+1,code=t) for i,t in enumerate(code)]
        def locate(lines):
            packet = dict(head=HEAD,files=[],context=dict(head={"io.py":"\n".join(lines)}))
            return [r["line"] for r in quality_gate.locate_quotes(rows,packet)]
        self.assertEqual(locate(["",""]+code),[3,4])
        self.assertEqual(locate(["","",code[0],"",code[1]]),[1,2])
        self.assertEqual(locate(["",""]+code+[code[1]]),[1,2])

    def test_keep_linked_function_when_entire_group_exceeds_budget(self):
        path = "wire.py"
        rows = [dict(path=path,side="head",start=i,text="x"*n)
                for i,n in [(1,3000),(6,400),(10,300)]]
        data = dict(files=[dict(path=path,diff="+run")],context=dict(fragments=rows))
        packet = dict(head=HEAD, modules=[], context={}, contract_evidence=[
            dict(path=path,start=10,role="constraint",ref=HEAD)])
        output = quality_gate.verification_packet(data, packet, {"N1":dict(path=path)}, 840)
        self.assertEqual(output["context"]["fragments"],[rows[2]])
        self.assertLessEqual(len(json.dumps(output).encode()),840)
        self.assertEqual(len(data["context"]["fragments"]),3)

    def test_negative_observation_vs_uncertain_counterexample(self):
        packet = dict(head=HEAD, files=[], context=dict(head=self.raw),contract_evidence=[])
        cite = dict(path=self.path,line=3,code="return TABLE[fmt]")
        def verdict(counter):
            check = dict(status="open", citations=[cite], chain="direct",counterexample=counter)
            return quality_gate.challenge_result(dict(path=self.path),check,packet)["status"]
        self.assertEqual(verdict("测试未验证返回值，只断言了调用次数"),"open")
        self.assertEqual(verdict("测试未验证返回值，无法判断是否执行"),"unknown")
        self.assertEqual(verdict("尚未验证返回值"),"unknown")

    def test_pinned_proof(self):
        packet = dict(files=[], head=HEAD, contract_evidence=self.plan()["evidence"])
        row = dict(path="codec/policy.py", line=2, code="if fmt != 'zip': raise ValueError()")
        self.assertEqual(quality_gate.proof(dict(citations=[row]),packet),[row])
        packet["head"] = "0"*40
        self.assertFalse(quality_gate.proof(dict(citations=[row]),packet))

    def test_budget_does_not_claim_coverage(self):
        data = dict(_contract_plan=self.plan(), _critical=[self.path])
        packet = dict(context=dict(head=self.raw),files=list(self.files.values()),file_scope=dict(paths=list(self.raw)))
        for opts in [dict(options(),session_input_limit=1),options()]:
            delivered = set()
            invoke = Mock(side_effect=efficiency.BudgetExceeded())
            stats = dict(calls=0,token_budget=350000)
            self.assertFalse(cr.independent(data,packet,opts,stats,invoke,"auto",delivered,""))
            self.assertEqual(invoke.call_count, int(opts["session_input_limit"] > 1))
            self.assertFalse(delivered)
            self.assertEqual(stats["contract_review"]["status"],"budget")

    def test_reader_precedes_synthesis_and_preserves_challenge(self):
        repo = Mock(github=False)
        texts = dict(self.repo, **self.raw)
        data = dict(repository="github:demo/project",pr=7,head=HEAD,command="review",skipped=0,
                    files=list(self.files.values()),snapshot=dict(title="Archive support",body=""))
        memory = review_memory.Memory(Path("."),{},ephemeral=True,opts=options())
        token = review_memory.current.set(memory)
        self.addCleanup(review_memory.current.reset,token)
        token = agent.usage.set(dict(calls=0,token_budget=350000,max_model_calls=10))
        self.addCleanup(agent.usage.reset,token)
        stages = []
        def invoke(prompt,path,schema):
            stages.append(schema)
            if schema == "module.json":
                self.assertIn("def allow",prompt)
                self.assertNotIn("previous",prompt)
                return module_reply(findings=[finding(path=self.path,code=self.raw[self.path].splitlines()[0],
                    line=1,severity="P2",verification_required=False)])
            if schema == "schema.json":
                self.assertIn("def test_invalid",prompt)
                return result()
            self.assertEqual(schema,"contract_verify.json")
            self.assertIn("S1",json.loads(prompt.splitlines()[-1])["items"])
            return dict(checks=[])
        with patch.object(context,"tree",return_value=(dict.fromkeys(texts,"100644"),True)), \
             patch.object(context,"audit_changes",return_value={}), \
             patch.object(context,"read",side_effect=lambda repo,p,sha,limit:texts[p]), \
             patch.object(agent,"invoke",side_effect=invoke):
            data["context"]=context.collect(repo,data,options(),{},[])
            reply=agent.review(data)
        self.assertEqual(stages,["module.json","schema.json","contract_verify.json"])
        self.assertIn("暂不评分",reply)
        self.assertEqual(data["_quality"]["decisions"]["S1"],"unverified")
