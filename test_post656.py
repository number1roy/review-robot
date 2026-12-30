"""Fixed-size #1314 replay and bounded caller/supplement regressions."""
import json
from unittest import TestCase
from unittest.mock import Mock, patch

import agent
import source_budget as sb
from test_post65 import collect
from test_v6 import HEAD, result


class Coverage(TestCase):
    def case(self, **opts):
        wrapper = "layers/sparse_flash_attn.py"
        v2 = "layers/sparse_flash_attn_rf_v2.py"
        v3 = "layers/sparse_flash_attn_rf_v3.py"
        test = "tests/test_sparse_flash_attn_rf_v2.py"
        sources = {
            wrapper: ("from .sparse_flash_attn_rf_v3 import attention\n" + "#\n" * 100).ljust(27771),
            v2: ("def pack(q):\n    # " + "x" * 11000 + "\n    return q.T\n\n").ljust(31503),
            test: ("class TestPacking:\n    pass\n").ljust(19320),
            v3: ("from .sparse_flash_attn_rf_v2 import pack as rearrange\n"
                 "def attention(q, layout):\n    z = rearrange(q)\n    # " + "x" * 21000
                 + "\n    return consume(z, layout)\n").ljust(47201),
        }
        diffs = {
            wrapper: "@@ -1 +1 @@\n-old\n+from .sparse_flash_attn_rf_v3 import attention",
            v2: "@@ -3 +3 @@\n-    return q\n+    return q.T",
            test: "@@ -1 +1 @@\n-old\n+class TestPacking:",
        }
        for p, n in zip((wrapper, v2, test), (2980, 2097, 3805)):
            diffs[p] = diffs[p].replace("-old", "-" + "x" * (n - len(diffs[p]) + 3))
        return collect(sources, diffs, **opts)

    def test_1314(self):
        d = self.case()
        sent = {}

        def invoke(prompt, path, schema):
            self.assertEqual(schema, "schema.json")
            sent.update(json.loads(prompt.splitlines()[-1])["pr"])
            return result()

        with patch.object(agent, "invoke", invoke):
            body = agent.review(d)
        info = d["_quality"]["source_coverage"]
        self.assertIn("100/100", body)
        self.assertEqual(info["critical_chars"], 78594)
        self.assertEqual((info["covered"], info["critical"]), (3, 3))
        self.assertGreater(info["expanded_chars"], 0)
        self.assertLessEqual(info["sent_chars"], info["max_chars"])
        self.assertLessEqual(info["max_chars"], 120000)
        self.assertLessEqual(info["reads"], 24)
        ctx = sent["context"]
        self.assertEqual(sb.supplied(ctx), set(d["_critical"]))
        self.assertGreater(info["structured"], 0)
        self.assertGreater(info.get("caller_sent_chars", 0), 20000)
        callers = [x for x in ctx["contracts"] if x.get("caller") == "attention"]
        self.assertEqual([r["start"] for r in callers], [1, 2])
        self.assertIn("pack as rearrange", callers[0]["text"])
        self.assertIn("consume(z, layout)", callers[1]["text"])
        self.assertEqual(callers[1]["anchors"][0]["symbol"], "pack")
        self.assertEqual(callers[1]["ref"], HEAD)

    def test_hard_limit(self):
        d = self.case(max_extra_context_chars=8000)
        info = sb.audit(d, d, set())
        self.assertEqual(info["max_chars"], 8000)
        self.assertLessEqual(info["sent_chars"], 8000)
        self.assertTrue(info["missing"])
        a = result()
        sb.require_sources(a, info)
        self.assertTrue(a["partial"])

    def test_token_limit(self):
        for opts in [dict(token_budget=20000), dict(session_input_limit=20000)]:
            d = self.case(**opts)
            self.assertEqual(d["_source_budget"]["max_chars"], 60000)
            self.assertLessEqual(d["_source_budget"]["initial_chars"], 60000)

    def test_prefer_test_compression(self):
        files = {p: dict(diff="@@ -2 +2 @@\n-    pass\n+    return 1")
                 for p in ("impl.py", "tests/test_impl.py")}
        texts = {p: "def fn():\n    return 1\n".ljust(500) for p in files}
        self.assertEqual(list(sb.plan(files, texts, 600)), ["tests/test_impl.py"])

    def test_unrelated_caller(self):
        p = "src/op_v2.py"
        for source in ["from other import fn\ndef f(): return fn()",
                       "from .op_v2 import fn\ndef f(): return 1",
                       "from .op_v2 import fn\ndef invalid("]:
            rows = sb.caller_contracts(
                {p: dict(diff="@@ -2 +2 @@\n-    pass\n+    return 1")},
                {p: "def fn():\n    return 1\n"},
                {"src/op_v3.py": "100644"}, Mock(return_value=source), HEAD, 1000,
            )
            self.assertFalse(rows)

    def test_supplement_twice(self):
        self.followup(False)

    def test_no_duplicate_retry(self):
        self.followup(True)

    def followup(self, repeat):
        a = dict(result(), partial=True, gap="first.py")
        b = dict(result(), partial=True, gap="second.py")
        answers = iter([a, b, result()])
        prompts = []

        def invoke(prompt, path, schema):
            prompts.append(prompt)
            return next(answers)

        def supply(gap):
            return [dict(path="first.py" if repeat else gap, start=1, side="head",
                         fragment=True, text="original" if repeat else gap + "-evidence")]

        data = dict(files=[dict(path="a", diff="+x")], head=HEAD, _supplement=supply)
        with patch.object(agent, "invoke", invoke), patch.object(agent, "skill", return_value=""):
            body = agent.review(data)
        if repeat:
            self.assertEqual(len(prompts), 2)
            self.assertIn("暂不评分", body)
        else:
            self.assertEqual(len(prompts), 3)
            self.assertIn("first.py-evidence", prompts[-1])
            self.assertIn("second.py-evidence", prompts[-1])
            self.assertIn("100/100", body)

    def test_single_large_source(self):
        text = "x=1\n".ljust(74500)
        d = collect({"large.py": text})
        self.assertEqual(d["context"]["head"].get("large.py"), text)
        self.assertGreater(d["_source_budget"].get("expanded_chars", 0), 0)

    def test_second_window_continues(self):
        import context
        from options import options

        data = dict(head=HEAD, files=[dict(path="a.py", diff="+a")], snapshot={})
        source = "line\n" * 3000
        index = {"a.py": "100644", "other.py": "100644"}
        with patch.object(context, "tree", return_value=(index, True)), \
                patch.object(context, "read", side_effect=lambda r, p, h, l: source if p=="other.py" else "pass"):
            context.collect(Mock(github=False), data, options(), {}, [])
            first = data["_supplement"]("other.py")[0]
            second = data["_supplement"]("other.py")[0]
        self.assertEqual(second["start"], first["start"] + len(first["text"].splitlines()))
        self.assertEqual(data["_source_budget"]["reads"], 2)

    def test_budget_blocks_retry(self):
        d = dict(head=HEAD, files=[dict(path="a.py", diff="+a")], _supplement=Mock())
        token = agent.usage.set(dict(calls=1, max_model_calls=2, token_budget=350000))
        self.addCleanup(agent.usage.reset, token)
        with patch.object(agent, "skill", return_value=""), patch.object(
                agent, "invoke", return_value=dict(result(), partial=True, gap="other.py")):
            self.assertIn("暂不评分", agent.review(d))
        d["_supplement"].assert_not_called()
