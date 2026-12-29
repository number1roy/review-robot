"""Regression cases using the normal task, persistence and rendering paths."""

import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import agent
import context
import review_memory
from options import options
from platforms import Repo
from test_inline import DIFF
from test_scheduler import Fake
from test_v6 import HEAD, finding, result
from twin import Twin
from verification.engine import Engine
from verification.registry import evaluate

F = finding(severity="P2")
G = dict(F, root="second", evidence="other input")
H = dict(F, root="third", line=4, code="more()", title="third")


def check(key, status):
    return dict(id=key, status=status, evidence="kernel.py:3 契约检查")


class Regression(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.t = Twin(Path(folder.name) / "test.sqlite", "bot", True)
        self.addCleanup(self.t.db.close)
        self.r = Fake()
        self.r.changes = lambda n: ([dict(path="kernel.py", diff=DIFF)], 0)
        self.sent = []
        self.r.post_inline = lambda n, h, p, l, b: (
            self.sent.append(l) or dict(id=len(self.sent))
        )
        self.calls = []

    def push_revision(self, version, diff):
        self.r.version = version
        self.r.scan = lambda *args: (
            (n, dict(row, _head=version)) for n, row in Fake.scan(self.r, *args)
        )
        self.r.changes = lambda n: ([dict(path="kernel.py", diff=diff)], 0)

    def send(
        self, cmd, fs=(), refs=(), checks=(), follow=(), partial=False, status="done"
    ):
        a = result(*fs)
        a.update(recommendation="建议合入", followup=list(follow), partial=partial)
        if refs:
            a["ratings"][1].update(
                value="1", refs=list(refs), evidence="bad input", details=["bad input"]
            )

        def invoke(prompt, path, schema):
            self.calls.append(schema)
            if schema == "verify.json":
                if isinstance(checks, Exception):
                    raise checks
                return dict(checks=list(checks))
            if schema == "route.json":
                return dict(operators=[], topics=[], uncertain=False)
            m = review_memory.current.get()
            if not m.sid:
                m.sid = str(uuid4())
            return a

        self.r.requests.append((1, cmd))
        with (
            patch.object(agent, "invoke", invoke),
            patch.object(agent, "skill", return_value=""),
        ):
            self.t.poll(self.r)
            self.t.drain(self.r)
        row = self.t.db.execute(
            "select status,baseline,error,review_json,artifact,answer from tasks order by rowid desc limit 1"
        ).fetchone()
        self.assertEqual(row[0], status, row[:3])
        self.history = json.loads(row[3] or "{}")
        self.report = json.loads(row[4] or "{}")
        self.baseline = row[1]
        return row[-1]

    def test_unverified_score(self):
        body = self.send(
            "review", [dict(F, complex=True)], ["N1"], [check("N1", "unknown")]
        )
        self.assertIn("暂不评分", body)
        self.assertNotIn("建议合入", body)
        self.assertEqual(self.baseline, 0)

    def primary(self):
        self.send("review", [finding()], ["N1"], [check("N1", "open")])
        self.calls.clear()

    def test_history_unknown(self):
        self.primary()
        c = check("R1-1", "unknown")
        self.send("recheck", [F], ["N1"], [c, check("N1", "open")], [c])
        self.assertEqual(self.history["checks"]["R1-1"]["status"], "unknown")
        self.assertIsNone(self.report["points"])

    def test_render_ids(self):
        self.send("review", [F, G, H], ["N2"])
        self.assertEqual(self.sent, [3, 3, 4])
        self.assertIn("other input", self.history["open"]["R1-2"])
        self.assertEqual(self.report["rows"][1]["refs"], ["R1-2"])
        self.assertEqual(len(self.history["roots"]), 3)

    def test_partial_review(self):
        self.send("review", partial=True)
        self.send("review")
        self.assertEqual(self.calls.count("schema.json"), 2)
        self.send("review", status="duplicate")

    def test_timeout(self):
        body = self.send(
            "review", [finding()], ["N1"], subprocess.TimeoutExpired("codex", 600)
        )
        self.assertIn("暂不评分", body)
        self.assertEqual(self.calls.count("schema.json"), 1)
        self.assertFalse(self.sent)

    def test_revoke(self):
        r = self.r
        r.body = "@bot review"
        r.current_comment = lambda n, cid: dict(user=dict(id=7), body=r.body)
        setter = r.post_inline

        def edit(*args):
            r.body = "withdraw"
            return setter(*args)

        r.post_inline = edit
        self.send("review", [F, H], ["N1"], status="superseded")
        self.assertEqual(self.sent, [3])
        self.assertFalse(r.posts)

    def test_invalid_regression(self):
        self.primary()
        c = check("R1-1", "regressed")
        self.send("recheck", [], ["R1-1"], [c], [c])
        self.assertIn("verify.json", self.calls)
        self.assertEqual(self.history["checks"]["R1-1"]["status"], "unknown")

    def test_new_root_elsewhere(self):
        self.send("review", [F], ["N1"])
        self.push_revision("next", DIFF.replace("more()", "bad()"))
        verified = dict(check("N1", "open"), consequence="defect",
                        reachability="kernel.py:4 repeats the invalid call")
        self.send("recheck", [dict(G, line=4)], ["N1"], [verified], [check("R1-1", "open")])
        self.assertEqual(self.sent, [3, 4])
        self.assertEqual(len(self.history["open"]), 2)

    def test_score_isolation(self):
        self.send("review fresh", [F], ["N1"], partial=True)
        body = self.send("score", [H], ["N1"])
        self.assertIn("kernel.py:4", body)
        self.assertNotIn("kernel.py:3", body)

    def test_syntax_does_not_refute_runtime_bug(self):
        self.r.changes = lambda n: (
            [
                dict(
                    path="kernel.py",
                    diff="@@ -0,0 +1,2 @@\n+def get(x):\n+    return 1/x\n",
                )
            ],
            0,
        )
        x = dict(
            F,
            title="除零",
            line=2,
            code="return 1/x",
            evidence="x=0 时抛异常",
            verification="python",
            arguments=json.dumps(dict(op="syntax", basis="Python 语法")),
        )
        with patch.object(
            context,
            "collect",
            return_value={"head": {"kernel.py": "def get(x):\n    return 1/x\n"}},
        ):
            self.send(
                "review",
                [x],
                ["N1"],
                [
                    dict(
                        id="N1",
                        status="open",
                        local_relation="unrelated",
                        evidence="kernel.py:2 零输入没有保护",
                    )
                ],
            )
        self.assertEqual(self.sent, [2])
        self.assertEqual(self.report["points"], 83)

    def test_rebound(self):
        src = "def f(a,b): pass\nfrom math import sqrt as f\nf(4)"
        self.assertEqual(
            evaluate(
                dict(
                    validator="python", op="arity", symbol="f", line=3, path="kernel.py"
                ),
                {"kernel.py": src},
            )["result"],
            "inconclusive",
        )

    def test_moved_docstring(self):
        src = 'def different():\n    pass\n\ndef original():\n    """still here"""\n    pass'
        old = {
            "open": {"R1-1": "original docstring"},
            "anchors": {"R1-1": ["x.py", 2, '"""still here"""', "title"]},
        }
        engine = Engine(dict(context={"head": {"x.py": src}}), options())
        self.assertNotIn(
            ["R1-1", "different", "docstring_present", False], engine.history_facts(old)
        )
        old["symbols"] = {"R1-1": "original"}
        self.assertIn(
            ["R1-1", "original", "docstring_present", True], engine.history_facts(old)
        )

    def test_import_context(self):
        self.r.api = lambda *a, **k: None
        with (
            patch.object(
                context,
                "tree",
                return_value=({"main.py": "100644", "pkg/util.py": "100644"}, True),
            ),
            patch.object(context, "read", return_value="from pkg.util import x"),
        ):
            data = dict(
                files=[dict(path="main.py", diff="+from pkg.util import x")],
                snapshot={},
                head=HEAD,
            )
            self.assertIn(
                "pkg/util.py", context.collect(self.r, data, options(), {}, [])["head"]
            )

    def test_partial_platform(self):
        r = object.__new__(Repo)
        r.github = False
        r.snapshot = {"changed_files": 2}
        r.api = lambda *a, **kw: [dict(filename="main.py", patch=DIFF)]
        self.assertEqual(r.changes(1)[1], 1)

    def test_saved_symbol_survives_line_shift(self):
        code = '"""unnecessary"""'
        src = f"def original():\n    {code}\n    pass"
        self.r.changes = lambda n: (
            [
                dict(
                    path="kernel.py",
                    diff=f"@@ -0,0 +1,3 @@\n+def original():\n+    {code}\n+    pass",
                )
            ],
            0,
        )
        with patch.object(
            context, "collect", return_value={"head": {"kernel.py": src}}
        ):
            self.send("review", [dict(F, code=code, line=2)], ["N1"])
        self.assertEqual(self.history["symbols"], {"R1-1": "original"})
        changed = "def other():\n    pass\n\ndef original():\n    pass"
        facts = Engine(
            dict(context={"head": {"kernel.py": changed}}), options()
        ).history_facts(self.history)
        self.assertIn(["R1-1", "original", "docstring_present", False], facts)

    def test_receipt_origin(self):
        self.send("review", [F], ["N1"])
        self.assertEqual(self.report["origins"]["R1-1"], ["0", "old"])
        self.send("recheck", [], ["R1-1"], [], [check("R1-1", "open")])
        self.assertEqual(self.report["origins"]["R1-1"], ["0", "old"])
        self.assertIn("R1-1 · `kernel.py:3` · wrong call", self.send("score"))

    def test_verification_disabled(self):
        self.t.opts["independent_verification"] = False
        self.send("review", [finding(), H], ["N1"])
        self.assertNotIn("verify.json", self.calls)
        self.assertEqual(self.sent, [4])
        self.assertIsNone(self.report["points"])

    def test_verification_retries_only_missing(self):
        self.t.opts["max_verification_rounds"] = 2
        self.send("review", [finding()], ["N1"])
        self.assertEqual(self.calls.count("verify.json"), 2)
        self.assertIsNone(self.report["points"])

    def test_real_regression(self):
        self.send("review", [F], ["N1"])
        closed = check("R1-1", "fixed")
        self.push_revision("fixed", DIFF.replace("bad()", "good()"))
        self.send("recheck", [], [], [closed], [closed])
        self.push_revision("again", DIFF)
        verified = dict(check("N1", "open"), consequence="defect",
                        reachability="kernel.py:3 calls bad() again")
        self.send("recheck", [F], ["N1"], [verified])
        self.assertEqual(self.history["checks"]["R1-1"]["status"], "regressed")
        self.assertEqual(self.report["origins"]["R1-1"], ["2", "again"])

    def test_disabled_local_check_does_not_disable_high_risk_gate(self):
        self.t.opts["local_enabled"] = False
        self.send("review", [finding()], ["N1"], [check("N1", "unknown")])
        self.assertFalse(self.sent)
        self.assertIsNone(self.report["points"])

    def test_legacy_complete(self):
        self.send("review")
        with self.t.db:
            self.t.db.execute("update tasks set baseline=NULL")
        self.send("review", status="duplicate")

    def test_disabled_history_requires_evidence(self):
        self.primary()
        self.t.opts["independent_verification"] = False
        self.send("recheck", [], ["R1-1"], [], [check("R1-1", "open")])
        self.assertEqual(self.history["checks"]["R1-1"]["status"], "unknown")

    def test_duplicate_refs(self):
        self.send("review", [F, dict(F, code="more()", line=4)], ["N1", "N2"])
        self.assertEqual(self.report["rows"][1]["refs"], ["R1-1"])
        self.assertEqual(self.report["points"], 83)
