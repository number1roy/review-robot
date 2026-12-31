from unittest import TestCase
from unittest.mock import patch
import agent
from efficiency import Cache, hashes, focus, available, BudgetExceeded
import test_v621 as fixtures
from test_v621 import F, check
from test_inline import DIFF


class Efficiency(TestCase):
    def test_lru(self):
        c = Cache(1)
        stats = {}
        self.assertEqual(c.get("a", lambda: 1), 1)
        self.assertEqual(c.get("a", lambda: 2, stats), 1)
        self.assertEqual(stats["cache_hits"], 1)
        self.assertEqual(c.get("b", lambda: 3), 3)
        self.assertEqual(c.get("a", lambda: 2), 2)

    def test_limit(self):
        stats = dict(calls=1, max_model_calls=2, input_tokens=100, token_budget=100)
        token = agent.usage.set(stats)
        self.addCleanup(agent.usage.reset, token)
        with patch("agent.subprocess.run") as run, self.assertRaises(BudgetExceeded):
            agent.invoke("", "/usr/bin/true", "schema.json")
        run.assert_not_called()
        stats["input_tokens"] = 0
        self.assertFalse(available(stats, 1))
        self.assertTrue(available(stats))
        stats.update(verify_reserve=65,input_tokens=40)
        self.assertFalse(available(stats,stage="module",estimate=5))
        self.assertTrue(available(stats,stage="citation_repair",estimate=5))
        self.assertFalse(available(stats,stage="citation_repair",estimate=61))

    def test_route_cache(self):
        d = dict(
            repository="gitcode:Ascend/MindIE-SD",
            files=[dict(path="f", diff="+code")],
            _cache=Cache(),
            _fingerprint="a",
        )
        with patch.object(
            agent, "invoke", return_value=dict(operators=[], topics=[], uncertain=False)
        ) as run:
            for fp in ("a", "a", "b"):
                d["_fingerprint"] = fp
                agent.route(d, "auto")
            self.assertEqual(run.call_count, 2)

    def test_scope(self):
        files = [dict(path=k, diff="+a") for k in ("a", "b", "c")]
        previous = dict(
            contract="a",
            diff_hashes=hashes(files),
            open={"R": "P2"},
            anchors={"R": ["a"]},
        )
        files[1]["diff"] = "+b"
        self.assertEqual(focus(previous, files, "a"), files[:2])
        self.assertFalse(focus(previous, files, "b"))
        self.assertFalse(focus(previous, files[1:], "a"))
        previous["open"]["R"] = "P1"
        self.assertFalse(focus(previous, files, "a"))


class Focused(TestCase):
    setUp = fixtures.Regression.setUp
    send = fixtures.Regression.send

    def test_not_a_score(self):
        self.t.opts["focused_recheck"] = True
        self.r.changes = lambda n: (
            [dict(path="kernel.py", diff=DIFF), dict(path="a", diff="+a")],
            0,
        )
        self.send("review", [F], ["N1"])
        body = self.send("recheck", follow=[check("R1-1", "open")])
        self.assertIn("聚焦复检覆盖 1/2", body)
        self.assertIsNone(self.history["score"])
        self.assertFalse(self.report)
        self.assertEqual(self.baseline, 0)
