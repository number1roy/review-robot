"""Coverage must reflect the final prompt, including evidence dropped for budget."""
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import agent
import efficiency
import metrics
import planning
import reports
import review_memory
import source_budget as sb
from test_post65 import collect, SRC, CHANGE
from test_v6 import HEAD, result
from twin import Twin

IMPL = "pkg/route.py"
TEST = "tests/test_route_contract.py"
DIFF = "@@ -2 +2 @@\n-    return 0\n+    return 1"
PAIR = """from pkg.route import run as execute
class Suite:
    def test_main(self):
        assert execute() == 1

    def test_unrelated(self):
        assert True
"""


def case(limit=62000, test=PAIR):
    return collect({IMPL: "def run():\n    return 1\n".ljust(53995),
                    TEST: test.ljust(75000)}, {IMPL: DIFF}, max_extra_context_chars=limit)


class Evidence(TestCase):
    def review(self, d):
        memory = review_memory.Memory(Path("."), {}, ephemeral=True, fresh=True)
        token = review_memory.current.set(memory)
        self.addCleanup(review_memory.current.reset, token)

        def invoke(prompt, path, schema):
            self.assertEqual(schema, "schema.json")
            self.packet = json.loads(prompt.splitlines()[-1])["pr"]
            return result()

        with patch.object(agent, "invoke", invoke):
            text = agent.review(d)
        return text, memory.audit, d["_quality"]["source_coverage"]

    def test_test_method_and_reserve(self):
        d = case()
        _, a, info = self.review(d)
        rows = self.packet["context"]["contracts"]
        sent = "".join(r["text"] for r in rows if r.get("role") == "test")
        self.assertIn("import run as execute", sent)
        self.assertIn("assert execute() == 1", sent)
        self.assertNotIn("test_unrelated", sent)
        self.assertGreater(info["reserve_used"], 0)
        self.assertEqual(info["reads"], 2)
        self.assertEqual(a["coverage"]["grade"], "A")
        self.assertEqual((info["evidence_covered"], info["evidence_total"]), (2, 2))
        self.assertEqual(info["changed_full"], 1)
        self.assertLessEqual(info["sent_chars"], info["max_chars"])

    def test_required_group_lost(self):
        d = case()
        _, _, info = self.review(d)
        ctx = self.packet["context"]
        ctx["contracts"] = ctx["contracts"][:-1]
        trimmed = sb.audit(d, self.packet, set())
        self.assertEqual(trimmed["covered"], info["covered"])
        self.assertEqual(trimmed["missing_evidence"], [TEST])
        self.assertEqual(trimmed["evidence_covered"], 1)
        answer = result()
        sb.require_sources(answer, trimmed)
        self.assertTrue(answer["partial"])
        self.assertIn(TEST, answer["_source_gap"])

    def test_required_test_cannot_fit(self):
        d = case(limit=54000)
        text, a, info = self.review(d)
        self.assertIsNone(a["points"])
        self.assertIn("暂不评分", text)
        self.assertEqual(a["coverage"]["grade"], "C")
        self.assertLessEqual(info["sent_chars"], 54000)

    def test_optional_does_not_block(self):
        d = case(test=PAIR.replace("import run", "import other"))
        _, a, info = self.review(d)
        self.assertEqual(a["coverage"]["grade"], "A")
        self.assertEqual(info["evidence_total"], 1)

    def test_serialized_limit(self):
        d = case()
        packet = dict(files=d["files"], context=d["context"])
        baseline = planning.fit_review("", packet, {}, [], False, 100000, None)
        limit = (len(baseline.encode()) + 1) // 2 + 10
        try:
            fitted = planning.fit_review("", packet, {}, [], False, limit, None, d["_refill"])
        except efficiency.BudgetExceeded:
            self.fail("A refill must leave the already fitting request usable")
        self.assertLessEqual(len(fitted.encode()), 2*limit)
        self.assertFalse(packet["context"].get("contracts"))
        self.assertEqual(sb.audit(d, packet, set())["missing_evidence"], [TEST])

    def test_verify_reserve(self):
        d = case()
        packet = dict(files=d["files"], context=d["context"])
        stats = dict(token_budget=120000, input_tokens=85000, verify_reserve=10000)
        planning.fit_review("", packet, {}, [], False, 100000, stats, d["_refill"])
        self.assertFalse(packet["context"].get("contracts"))

    def test_definition(self):
        source = "from .lib import scale\ndef run():\n    return scale(1)\n"
        d = collect({IMPL: source.ljust(53995), "pkg/lib.py": "def scale(x):\n    return x*2\n".ljust(70000)},
                    {IMPL: "@@ -3 +3 @@\n-    return 0\n+    return scale(1)"})
        _, _, info = self.review(d)
        self.assertEqual(info["evidence_covered"], 2)
        self.assertTrue(any(r.get("role") == "definition" for r in self.packet["context"]["contracts"]))

    def test_structural_grade_and_report(self):
        d = collect({"impl.py": SRC + "#pad\n"*100}, {"impl.py": CHANGE},
                    max_extra_context_chars=300)
        _, a, info = self.review(d)
        t = Twin(":memory:", "bot")
        self.addCleanup(t.db.close)
        report = reports.score(t.db, "a", 1, a, "fp")
        self.assertIn("覆盖等级 A", report)
        self.assertIn("已读差异 1/1", report)
        self.assertIn("关键证据 1/1", report)
        self.assertIn("变更文件全文 0/1", report)
        t.db.execute("insert into tasks(repo,task_id,pr,cmd,status) values('a','1',1,'review','done')")
        t.db.execute("insert into telemetry values('a','1',?)", (json.dumps(d["_quality"]),))
        totals = metrics.aggregate(t.db)["source_coverage"]
        self.assertEqual(totals["diff_coverage"], 1)
        self.assertEqual(totals["full_text_coverage"], 0)
        self.assertEqual(totals["evidence_coverage"], 1)
        self.assertEqual(info["changed_full"], 0)

    def test_duplicate_is_not_complete(self):
        rows = sb.python_sections("impl.py", SRC, CHANGE, 500)
        rows[-1] = rows[0]
        self.assertFalse(sb.supplied(dict(fragments=rows)))

    def test_large_supplement_grows_only_to_cap(self):
        d = case(limit=61000, test=PAIR + "# pad\n"*3000)
        budget = d["_source_budget"]
        d["_supplement_room"] = 30000
        for _ in range(2):
            d["_supplement"](TEST)
        # A complete-line boundary can leave a few characters unused.
        self.assertGreater(budget["max_chars"], 60000)
        self.assertLessEqual(budget["max_chars"], 61000)
        self.assertEqual(budget["expanded_chars"], budget["max_chars"] - 60000)

    def test_net_reserve_excludes_growth(self):
        d = case(test=PAIR.replace("import run", "import other").replace(
            "assert execute()", "#" + "x"*4800 + "\n        assert execute()"))
        _, _, info = self.review(d)
        self.assertGreater(info["expanded_chars"], 0)
        self.assertEqual(info["reserve_used"], 4000)
        self.assertEqual(info["max_chars"] - info["sent_chars"], 2000)

    def test_complete_group_after_trim(self):
        d = collect({"impl.py": "x=1\n" + "#" * 9000})
        packet = dict(files=d["files"], context=d["context"])
        planning.fit_review("", packet, {}, [], False, 500, None)
        info = sb.audit(d, packet, set())
        self.assertEqual(info["changed_full"], 0)
        self.assertEqual(planning.coverage(dict(d, context=packet["context"]), result(), False, info), "A")
        packet["context"]["fragments"] = []
        info = sb.audit(d, packet, set())
        self.assertEqual(planning.coverage(dict(d, context=packet["context"]), result(), False, info), "C")

    def test_module_full_is_distinct(self):
        d = case()
        packet = dict(context={}, files=d["files"])
        self.assertEqual(sb.audit(d, packet, {IMPL})["changed_full"], 0)
        d["_module_full"] = {IMPL}
        self.assertEqual(sb.audit(d, packet, {IMPL})["changed_full"], 1)

    def test_independent_roles(self):
        impl = "from .lib import scale\ndef run():\n    return scale(1)\n"
        lib = "def wrapper():\n    from .route import run\n    return run()\ndef scale(x):\n    return x*2\n"
        d = collect({IMPL: impl.ljust(53995), "pkg/lib.py": lib.ljust(70000)},
                    {IMPL: "@@ -3 +3 @@\n-    return 0\n+    return scale(1)"})
        self.review(d)
        rows = self.packet['context']['contracts']
        self.assertTrue(any(r.get('caller') for r in rows))
        self.assertTrue(any('def scale' in r['text'] for r in rows))

    def test_shadowing(self):
        for body in ['def test_x(execute):\n    execute()', 'def test_x():\n    execute = mock\n    execute()',
                     'from other import run as execute\ndef test_x():\n    execute()']:
            d = case(54000, 'from pkg.route import run as execute\n' + body)
            self.assertFalse(d['_required_groups'])

    def test_physical_lines(self):
        d = case(test='# header\fcontinued\r\n' + PAIR)
        self.review(d)
        rows = self.packet['context']['contracts']
        self.assertIn('import run', rows[0]['text'])
        self.assertIn('assert execute()', rows[1]['text'])
