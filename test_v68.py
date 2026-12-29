import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from types import SimpleNamespace

import agent
from providers import codex_cli, deepseek, recovery
import review_memory
import shadow
import snapshots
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
        self.cfg["prices"] = {"ds": [2, 1, 5]}
        self.data = dict(
            command="review",
            repository=self.repo.key,
            pr=1,
            head="old",
            snapshot=dict(base="base"),
            files=self.repo.changes(1)[0],
            skipped=0,
        )
        self.sample = snapshots.freeze(self.data)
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
        self.assertFalse(t.capture.directory.exists())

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

    def test_capture(self):
        self.cfg.update(shadow_capture=dict(percent=100, repositories=[Fake.key]))
        t = self.start()
        with patch.object(deepseek, "invoke", side_effect=response):
            t.drain(self.repo)
        files = list(t.capture.directory.glob("*.json"))
        self.assertEqual(len(files), 1)
        raw = json.loads(files[0].read_text())
        self.assertEqual(files[0].stem, snapshots.validate(raw))
        self.assertEqual(raw["previous"], {})
        self.assertNotIn("session_id", files[0].read_text())
        self.assertFalse(self.repo.posts)
        self.assertFalse(t.capture.selected(dict(self.data, repository="github:a/b")))

    def test_capture_failure(self):
        self.cfg.update(shadow_capture=dict(percent=100, repositories=[Fake.key]))
        t = self.start()
        with (
            patch.object(deepseek, "invoke", side_effect=response),
            patch.object(snapshots, "save", side_effect=OSError()),
        ):
            t.drain(self.repo)
        self.assertEqual(t.db.execute("select status from tasks").fetchone(), ("done",))

    def test_history_filters(self):
        m = review_memory.Memory(
            self.root, {"work_id": "secret", "open": {"R1-1": "bad"}}, sid="secret"
        )
        frozen = snapshots.freeze(
            dict(self.data, _cache="secret", _supplement=lambda: None), m
        )
        self.assertNotIn("secret", json.dumps(frozen))
        self.assertIn("R1-1", frozen["previous"]["open"])

    def test_shadow(self):
        with patch.object(deepseek, "invoke", side_effect=response):
            row = shadow.evaluate(self.sample, "ds", self.cfg)
        self.assertEqual(row["status"], "ok", row)
        self.assertEqual(row["findings"].keys(), {"R1-1"})
        self.assertAlmostEqual(row["cost"], 0.00046)
        self.assertEqual(shadow.dimensions(row)[1], "1/3")
        self.assertEqual(
            shadow.dimensions(dict(row, ratings=[])), shadow.dimensions(row)
        )
        self.assertIsNone(review_memory.current.get())
        self.assertFalse(codex_cli.isolated.get())
        self.assertIsNone(recovery.task.get())
        self.assertIsNone(agent.usage.get())
        self.assertFalse(self.db.exists())
        root = next(iter(row["roots"]))
        labels = {row["case"]: dict(expected=["bug"], aliases={root: "bug"})}
        text = shadow.report([row, dict(row, provider="other")], labels)
        self.assertIn("共同根因 1", text)
        self.assertIn("1/1", text)
        self.assertNotIn("1/1", shadow.report([row], {}))

    def test_ephemeral(self):
        def invoke(args, **kw):
            self.assertIn("--ephemeral", args)
            self.assertNotIn("resume", args)
            schema = Path(args[args.index("--output-schema") + 1]).name
            Path(args[args.index("-o") + 1]).write_text(
                json.dumps(response(None, "", schema, None)[0])
            )
            return SimpleNamespace(returncode=0, stdout="")

        with patch("providers.codex_cli.subprocess.run", side_effect=invoke) as mock:
            row = shadow.evaluate(self.sample, "cli", self.cfg)
        self.assertEqual(mock.call_count, 2)
        self.assertEqual(row["status"], "ok", row)
        self.assertIsNone(row["cost"])

    def test_shadow_authorization(self):
        self.sample["data"]["repository"] = "github:a/b"
        with (
            patch.object(deepseek, "invoke") as mock,
            self.assertRaises(deepseek.PermanentError),
        ):
            shadow.evaluate(self.sample, "ds", self.cfg)
        mock.assert_not_called()

    def test_labels(self):
        row = dict(
            findings={"R1-1": "a", "R1-2": "b"},
            roots={"a": "R1-1", "b": "R1-2"},
            checks={"old": "fixed"},
            provider="a",
        )
        m = shadow.compare(
            row,
            dict(
                expected=["cause", "missing"],
                aliases={"a": "cause", "b": "cause"},
                checks={"old": "open"},
            ),
        )
        self.assertEqual(
            (m["hits"], m["duplicates"], m["wrong_close"], m["correct"]), (1, 1, 1, 0)
        )

    def test_batch(self):
        path = snapshots.save(self.root, self.sample)
        out = self.root / "results"
        with patch.object(deepseek, "invoke", side_effect=response) as mock:
            for _ in range(2):
                self.assertFalse(shadow.batch([path], self.cfg, ["ds"], out, 1))
            self.assertEqual(mock.call_count, 2)
            path.write_text(json.dumps(dict(self.sample, last_round=5)))
            with self.assertRaises(ValueError):
                shadow.batch([path], self.cfg, ["ds"], out, 1)
            self.assertEqual(mock.call_count, 2)

    def test_failure(self):
        with patch.object(
            deepseek, "invoke", side_effect=deepseek.PermanentError("secret")
        ):
            row = shadow.evaluate(self.sample, "ds", self.cfg)
        self.assertEqual(row["status"], "failed")
        self.assertNotIn("secret", json.dumps(row))
        self.assertIn("PermanentError", shadow.report([row], {}))
        self.assertIsNone(row["cost"])

    def test_shadow_cost_limit(self):
        self.cfg["shadow_cost_limit"] = 0.0001
        one = snapshots.save(self.root, self.sample)
        two = snapshots.save(self.root, dict(self.sample, last_round=1))
        out = self.root / "results"
        with patch.object(deepseek, "invoke", side_effect=response):
            shadow.batch([one, two], self.cfg, ["ds"], out, 2)
            self.assertEqual(len(list(out.iterdir())), 1)
            self.cfg["prices"]["ds"][0] = 4
            with self.assertRaises(ValueError):
                shadow.batch([one], self.cfg, ["ds"], out, 2)

    def test_observation(self):
        import observation

        t = self.start()
        with t.db:
            t.db.execute(
                "UPDATE tasks SET cmd='recheck',status='done',review_json=?",
                (
                    json.dumps(
                        dict(
                            checks={"R1-1": {"status": "unknown", "evidence": "secret"}}
                        )
                    ),
                ),
            )
        report = observation.report(t.db)
        self.assertIn("unknown | 1 | 100.0%", report)
        self.assertNotIn("secret", report)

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
