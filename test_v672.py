import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError

import agent
from providers import codex_cli, deepseek
from test_inline import DIFF
from test_scheduler import Fake
from test_v6 import result
from test_v621 import F
from test_v67 import config, envelope
from twin import Twin

TOKENS = dict(input_tokens=100, cached_input_tokens=20, output_tokens=10)
ROUTE = dict(operators=[], topics=[], uncertain=False)


def response(cfg, prompt, schema, timeout):
    if schema == "route.json":
        return ROUTE, TOKENS
    a = result(dict(F))
    a.update(recommendation="建议修改后复检")
    a["ratings"][1].update(
        value="1", refs=["N1"], evidence="bad input", details=["bad input"]
    )
    return a, TOKENS


class Cases(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "sample.sqlite"
        self.repo = Fake()
        self.repo.requests = [(1, "review")]
        self.repo.changes = lambda n: ([dict(path="kernel.py", diff=DIFF)], 0)
        self.cfg = config()
        mock = patch("agent.skill", return_value="")
        mock.start()
        self.addCleanup(mock.stop)

    def start(self):
        t = Twin(self.db, "bot", config=self.cfg)
        self.addCleanup(t.db.close)
        t.poll(self.repo)
        return t

    def test_invalid_meter(self):
        obj = envelope(dict(operators=[], topics=[], uncertain=1))
        with self.assertRaises(deepseek.InvalidResponse) as err:
            deepseek.parse(json.dumps(obj), json.loads(Path("route.json").read_text()))
        self.assertEqual(err.exception.tokens["input_tokens"], 100)

    def test_repair(self):
        broken = deepseek.InvalidResponse()
        broken.tokens = TOKENS
        with patch.object(
            deepseek,
            "invoke",
            side_effect=[
                (ROUTE, TOKENS),
                broken,
                response(None, "", "schema.json", None),
            ],
        ) as mock:
            t = self.start()
            t.drain(self.repo)
        self.assertEqual(t.db.execute("select status from tasks").fetchone(), ("done",))
        self.assertEqual(
            [c.args[2] for c in mock.call_args_list],
            ["route.json", "schema.json", "schema.json"],
        )
        stats = json.loads(t.db.execute("select data from telemetry").fetchone()[0])
        self.assertEqual(stats["input_tokens"], 300)
        self.assertEqual(stats["stages"]["review"]["retries"], 1)

    def test_retry_budget(self):
        self.cfg["review"] = dict(max_model_calls=1)
        with patch.object(deepseek, "invoke", side_effect=TimeoutError()) as mock:
            t = self.start()
            t.drain(self.repo)
        self.assertEqual(mock.call_count, 1)
        self.assertEqual(
            t.db.execute("select status from tasks").fetchone(), ("failed",)
        )

    def test_restart(self):
        t = self.start()
        with patch.object(
            deepseek,
            "invoke",
            side_effect=[(ROUTE, TOKENS), TimeoutError(), TimeoutError()],
        ):
            t.drain(self.repo)
        self.assertEqual(
            t.db.execute("select count(*) from remote_steps").fetchone(), (1,)
        )
        with t.db:
            t.db.execute("update tasks set ready=0")
        t.db.close()
        t = self.start()
        with patch.object(deepseek, "invoke", side_effect=response) as mock:
            t.drain(self.repo)
        self.assertEqual([x.args[2] for x in mock.call_args_list], ["schema.json"])
        self.assertEqual(
            t.db.execute("select count(*) from remote_steps").fetchone(), (0,)
        )
        self.assertEqual(t.db.execute("select status from tasks").fetchone(), ("done",))

    def test_cooldown(self):
        self.repo.requests.append((2, "review"))
        t = self.start()
        with patch.object(
            deepseek,
            "invoke",
            side_effect=HTTPError("", 429, "", {"Retry-After": "120"}, None),
        ) as mock:
            t.drain(self.repo)
        self.assertEqual(mock.call_count, 1)
        self.assertEqual(
            t.db.execute("select scope from cooldown").fetchall(),
            [("deepseek:DEEPSEEK_API_KEY",)],
        )
        self.assertEqual(
            t.db.execute(
                "select count(*) from tasks where status='pending'"
            ).fetchone(),
            (2,),
        )

    def test_mixed_cooldown(self):
        self.cfg = config("cli", recheck="ds", route="ds")
        self.repo.requests.append((2, "recheck"))
        t = self.start()
        with (
            patch.object(codex_cli, "invoke", side_effect=agent.RateLimited()),
            patch.object(deepseek, "invoke", side_effect=response) as remote,
        ):
            t.drain(self.repo)
        self.assertEqual(
            t.db.execute("select scope from cooldown").fetchall(), [("codex",)]
        )
        self.assertTrue(remote.called)
        self.assertEqual(
            t.db.execute("select status from tasks where pr=2").fetchone(), ("done",)
        )

    def test_auth_failure(self):
        t = self.start()
        with patch.object(deepseek, "invoke", side_effect=deepseek.CredentialError()):
            t.drain(self.repo)
        self.assertEqual(
            t.db.execute("select status from tasks").fetchone(), ("failed",)
        )
        self.assertEqual(
            t.db.execute("select scope from cooldown").fetchone(),
            ("deepseek:DEEPSEEK_API_KEY",),
        )
