from unittest import TestCase
from unittest.mock import patch
import json
from twin import Twin
import context, evaluate, metrics, agent
from options import options
from test_v6 import HEAD, result
from test_automatic import snapshot
from verification.engine import Engine


class Evaluation(TestCase):
    def test_detect_failure(self):
        report = evaluate.evaluate(
            [dict(case="miss", code="pass", empty=True, expect=["miss"], score=100)]
        )
        self.assertEqual(report["failures"], ["miss"])
        self.assertEqual(report["high_recall"], 0)

    def test_version(self):
        t = Twin(":memory:", "bot")
        self.addCleanup(t.db.close)
        for i, cmd in enumerate(["recheck", "review", "incremental"]):
            history = json.dumps(dict(score=90, mode=cmd)) if i != 1 else None
            t.db.execute(
                "insert into tasks(repo,task_id,pr,cmd,status,review_json) values('a',?,1,?,'done',?)",
                (i, cmd, history),
            )
            t.db.execute(
                "insert into telemetry values('a',?,?)",
                (
                    i,
                    json.dumps(
                        dict(
                            version="6.6.0",
                            coverage="D" if i == 1 else "A",
                            elapsed_ms=50,
                        )
                    ),
                ),
            )
        self.assertEqual(metrics.aggregate(t.db, "6.6.0")["score_rate"], 0.5)
        self.assertEqual(metrics.aggregate(t.db, "legacy")["prs"], 0)

    def test_mixed_file(self):
        d = snapshot({"op.cpp": "int tile = 10 / 3;\nSyncAll();"})
        e = Engine(d, options())
        e.preflight([dict(path="op.cpp", hunk="@@ -0,0 +2 @@\n+SyncAll();")])
        self.assertEqual([r["scope"]["operation"] for r in e.records], ["marker"])

    def test_fragments(self):
        d = dict(
            head=HEAD,
            files=[dict(path="x.py", diff="@@ -1 +21 @@\n-x\n+y")],
            snapshot={},
        )
        with (
            patch.object(context, "tree", return_value=({}, False)),
            patch.object(context, "read", return_value="x\n" * 55),
        ):
            ctx = context.collect(
                type("Repo", (), {"api": None})(),
                d,
                dict(options(), max_extra_context_chars=50),
                {},
                [],
            )
        self.assertEqual(ctx["head"], {})
        self.assertEqual(ctx["fragments"][0]["start"], 6)
        self.assertEqual(len(ctx["fragments"][0]["text"]), 50)

    def test_supplement(self):
        d = dict(
            files=[dict(path="x", diff="+x")],
            head=HEAD,
            _supplement=lambda gap: [dict(text="guard", start=1)],
        )
        with (
            patch.object(
                agent,
                "invoke",
                side_effect=[dict(result(), partial=True, gap="guard.py"), result()],
            ) as invoke,
            patch.object(agent, "skill", return_value=""),
        ):
            self.assertIn("100/100", agent.review(d))
        self.assertEqual(invoke.call_count, 2)
        self.assertEqual(d["_quality"]["supplement_chars"], 5)
