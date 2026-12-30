"""Large PR budgeting, using synthetic data and measured routing cost."""
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import agent
import planning
import review_memory
from options import options
from regression_fixtures import module_reply
from test_v6 import result


class LargeReview(TestCase):
    def test_no_empty_modules(self):
        files = [dict(path=str(i), diff="x") for i in range(3)]
        batches = planning.balance([[f] for f in files], {})
        self.assertTrue(all(batches))
        self.assertCountEqual(sum(batches, []), files)

    def test_route_cost_with_32_files(self):
        sources = {f"src/f{i}.py": "x"*3000 for i in range(32)}
        data = dict(head="a"*40, command="review", pr=1247, snapshot={},
                    repository="gitcode:Ascend/MindIE-SD", skipped=0,
                    files=[dict(path=p, diff="@@ -1 +1 @@\n-old\n+"+"x"*5200, modified=True)
                           for p in sources], _source_budget={"reads":0},
                    _critical=list(sources), context=dict(head=sources, before={}, fragments=[]))
        stats = dict(calls=0, max_model_calls=10, token_budget=350000)
        memory = review_memory.Memory(Path("."), {}, ephemeral=True, fresh=True, opts=options())
        self.addCleanup(agent.usage.reset, agent.usage.set(stats))
        self.addCleanup(review_memory.current.reset, review_memory.current.set(memory))
        seen = set()
        stages = []

        def invoke(prompt, path, schema):
            stats["calls"] += 1
            stages.append(schema)
            if schema == "route.json":
                stats.update(input_tokens=72774, stages={"route":{"input_tokens":72774}})
                return dict(operators=[], topics=[], uncertain=False)
            self.assertLessEqual(len(prompt.encode()), 200000)
            body = json.loads(prompt.splitlines()[-1])
            seen.update(f["path"] for f in body.get("pr", body)["files"])
            if schema == "module.json":
                stats["input_tokens"] += 65000
                return module_reply()
            self.assertEqual(schema, "schema.json")
            return result()

        with patch.object(agent, "invoke", invoke):
            agent.review(data)
        self.assertEqual(stages.count("module.json"), 2)
        self.assertEqual(seen, set(sources))
        self.assertFalse(data["_quality"]["source_coverage"]["missing"])

    def test_challenge_restores_module_diff(self):
        import quality_gate
        files = [dict(path="other.py", diff="+"+"y"*5000),
                 dict(path="target.py", diff="@@ -0,0 +1 @@\n+run()")]
        data = dict(files=files, context=dict(head={"target.py":"run()"}))
        packet = dict(module_only=["target.py"], modules=[dict(paths=["target.py"])])
        out = quality_gate.verification_packet(data, packet, {"G1":{"path":"target.py"}}, 1000)
        self.assertEqual(out["files"], files[1:])
        self.assertEqual(out["omitted_for_verification"], ["other.py"])
        self.assertEqual(out["context"]["head"], data["context"]["head"])
        self.assertIn("module_only", packet)

    def test_duplicate_inventory_before_source_trim(self):
        paths = [f"tests/ops/long_component_test_{i}.sh" for i in range(32)]
        ctx = dict(changed=paths, head={paths[-1]:"x"*2307})
        packet = dict(modules=[dict(paths=paths[:-1])], context=ctx,
                      file_scope=dict(paths=paths), files=[dict(path=paths[-1],diff="+run")])
        payload = planning.fit_review("", packet, {}, [], False, 2650, {}, delivered=set())
        self.assertLessEqual(len(payload.encode()), 5300)
        sent = json.loads(payload)["pr"]
        self.assertEqual(sent["file_scope"]["paths"], paths)
        self.assertEqual(sent["context"]["head"][paths[-1]], "x"*2307)
        self.assertEqual(ctx["changed"], paths)

    def test_build_identity_retargets_cited_artifact_only(self):
        import inline
        path = "tests/conftest.py"
        lines = {33:'sources={p: digest(p) for p in HERE.glob("*.py")},',
                 37:'opp=os.getenv("ASCEND_CUSTOM_OPP_PATH"),',
                 38:'plugin_path=plugin,'}
        for refs, target in [([33,37],37), ([33],0), ([33,37,38],0)]:
            f = dict(path=path, line=33, side="new", title="续测未校验被测算子构建身份")
            verdict = dict(anchor_role="omission", anchor_line=33, anchor_reason="旁边补充构建标识",
                           citations=[dict(path=path,line=n,code=lines[n]) for n in refs])
            inline.semantic_anchor({path:lines}, f, verdict)
            self.assertEqual(f["line"], target)
