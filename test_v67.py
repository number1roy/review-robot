"""No network, credentials, persistent CLI sessions or production DB required."""

import json
import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4
from urllib.error import HTTPError

import agent
from migration import state, tools
from providers import deepseek
from providers.router import Router
from test_inline import DIFF
from test_scheduler import Fake
from test_v6 import result
from test_v621 import F, check
from twin import Twin

REMOTE = dict(
    type="deepseek_responses",
    model="deepseek-flash",
    credential_ref="DEEPSEEK_API_KEY",
    allowed_repositories=[Fake.key],
)


def config(default="ds", **routes):
    return dict(
        codex="/usr/bin/true",
        agent=dict(
            allow_remote_publish=True,
            default=default,
            providers=dict(ds=REMOTE, cli=dict(type="codex_cli")),
            routing=routes,
        ),
    )


def sample(schema):
    if "enum" in schema:
        return schema["enum"][0]
    kind = schema["type"]
    if kind == "object":
        return {k: sample(v) for k, v in schema["properties"].items()}
    return {"boolean": False, "integer": 1, "array": [], "string": "ok"}[kind]


def envelope(answer):
    return dict(
        status="completed",
        output=[
            dict(type="reasoning", summary=[]),
            dict(
                type="message",
                role="assistant",
                content=[dict(type="output_text", text=json.dumps(answer))],
            ),
        ],
        usage=dict(
            input_tokens=100,
            output_tokens=20,
            input_tokens_details=dict(cached_tokens=40),
        ),
    )


class Provider(TestCase):
    def test_all_schemas(self):
        for name in ("route", "module", "schema", "verify", "incremental", "summary", "claim"):
            schema = json.loads((agent.ROOT / (name + ".json")).read_text())
            value = sample(schema)
            if "ratings" in value:
                value["ratings"] = result()["ratings"]
            parsed, usage = deepseek.parse(json.dumps(envelope(value)), schema)
            self.assertEqual(parsed, value)
            self.assertEqual(usage["cached_input_tokens"], 40)
            value["injected"] = True
            with self.assertRaises(deepseek.InvalidResponse):
                deepseek.parse(json.dumps(envelope(value)), schema)

    def test_invalid(self):
        schema = json.loads((agent.ROOT / "route.json").read_text())
        bad = envelope(dict(operators=[True], topics=[], uncertain=False))
        for body in [
            bad,
            dict(bad, status="incomplete"),
            dict(bad, output=[]),
            dict(bad, output=[dict(type="function_call")]),
            {},
        ]:
            with self.assertRaises(deepseek.InvalidResponse):
                deepseek.parse(json.dumps(body), schema)

    def test_verify_rejects_markdown(self):
        schema = json.loads((agent.ROOT / "verify.json").read_text())
        body = envelope(dict(checks=[]))
        content = body["output"][1]["content"][0]
        content["text"] = "```json\n" + content["text"] + "\n```"
        with self.assertRaises(deepseek.InvalidResponse):
            deepseek.parse(json.dumps(body), schema)

    def test_request(self):
        with (
            patch.dict(os.environ, DEEPSEEK_API_KEY="fixture", GITCODE_TOKEN="private"),
            patch("providers.deepseek.build_opener") as factory,
        ):
            op = factory.return_value.open
            res = op.return_value.__enter__.return_value
            res.headers.get_content_type.return_value = "application/json"
            res.read.return_value = json.dumps(
                envelope(dict(purpose="ok", changes=[], impact=""))
            ).encode()
            answer, _ = deepseek.invoke(REMOTE, "sample", "summary.json", lambda: 10)
            self.assertEqual(answer["purpose"], "ok")
            req = op.call_args.args[0]
            self.assertEqual(req.full_url, deepseek.URL)
            self.assertNotIn("private", str(req.headers))
            self.assertEqual(
                json.loads(req.data)["text"]["format"]["type"], "json_schema"
            )
            body = json.loads(req.data)
            self.assertIn(
                json.dumps(
                    body["text"]["format"]["schema"],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                body["instructions"],
            )
            self.assertEqual(body["input"], "sample")
            op.side_effect = HTTPError("", 401, "", None, None)
            with self.assertRaises(deepseek.PermanentError):
                deepseek.invoke(REMOTE, "sample", "summary.json", lambda: 10)

    def test_isolation(self):
        plan = Router(config())
        self.assertIsNone(plan.cli)
        with (
            patch.object(deepseek, "invoke") as fn,
            self.assertRaises(deepseek.PermanentError),
        ):
            plan.run(
                dict(repository="github:x/y", command="review"),
                lambda _: agent.invoke("", "auto", "schema.json"),
            )
        fn.assert_not_called()
        for override in [
            dict(endpoint="https://invalid.example"),
            dict(allowed_repositories=["*"]),
            dict(credential_ref="GITCODE_TOKEN"),
        ]:
            cfg = config()
            cfg["agent"]["providers"]["ds"] = dict(REMOTE, **override)
            with self.assertRaises(ValueError):
                Router(cfg)

    def test_publish_opt_in(self):
        cfg = config()
        del cfg["agent"]["allow_remote_publish"]
        Router(cfg).check_publish(False)
        with self.assertRaises(ValueError):
            Router(cfg).check_publish(True)

    def test_alias_does_not_change_binding(self):
        cfg = config("cli")
        cfg["agent"]["providers"]["alternate"] = dict(type="codex_cli")
        cfg["agent"]["routing"] = {"recheck": "alternate"}
        router = Router(cfg)
        self.assertEqual(
            router.select(Fake.key, "review")[2], router.select(Fake.key, "recheck")[2]
        )

    def test_routing(self):
        r = Router(config("cli", verify="ds", recheck="ds"))
        for cmd, stage, backend in [
            ("review fresh", "review", "cli"),
            ("recheck", "supplement", "ds"),
            ("review", "verify", "ds"),
            ("score", "review", "cli"),
        ]:
            self.assertEqual(r.select(Fake.key, cmd, stage)[0], backend)


class Switching(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db.sqlite"
        self.repo = Fake()
        self.repo.changes = lambda n: ([dict(path="kernel.py", diff=DIFF)], 0)
        self.repo.post_inline = lambda *args: {"id": "sent"}
        self.inputs = []
        self.sids = []
        self.t = None

    def step(self, backend, cmd, answer, checks=(), fail=False):
        t = Twin(self.path, "bot", True, config=config(backend))
        self.addCleanup(t.db.close)
        self.t = t
        self.repo.requests.append((1, cmd))

        def respond(schema, prompt):
            if schema == "route.json":
                return dict(operators=[], topics=[], uncertain=False)
            if schema == "verify.json":
                return dict(checks=list(checks))
            self.inputs.append(json.loads(prompt.splitlines()[-1])["previous"])
            return answer

        def cli(args, **kwargs):
            schema = Path(args[args.index("--output-schema") + 1]).name
            sid = args[-2] if "resume" in args else str(uuid4())
            if schema == "schema.json":
                self.sids.append(sid)
                if fail:
                    return SimpleNamespace(returncode=1, stderr="failure", stdout="")
            Path(args[args.index("-o") + 1]).write_text(
                json.dumps(respond(schema, kwargs["input"]))
            )
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(dict(type="thread.started", thread_id=sid)),
            )

        def remote(cfg, prompt, schema, timeout):
            return respond(schema, prompt), dict(input_tokens=9, output_tokens=2)

        with (
            patch("agent.subprocess.run", side_effect=cli) as run,
            patch.object(deepseek, "invoke", side_effect=remote) as api,
            patch("agent.skill", return_value=""),
        ):
            t.poll(self.repo)
            t.drain(self.repo)
            if backend == "cli":
                api.assert_not_called()
            else:
                run.assert_not_called()
        row = t.db.execute(
            "SELECT status,session_id,review_json FROM tasks ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(row[0], "pending" if fail else "done")
        return row[1], json.loads(row[2] or "{}")

    def test_pure_remote_http_flow(self):
        t = Twin(self.path, "bot", True, config=config())
        self.addCleanup(t.db.close)
        self.repo.requests.append((1, "review"))

        def handle(request, timeout):
            from unittest.mock import MagicMock

            obj = json.loads(request.data)
            schema = obj["text"]["format"]["schema"]
            payload = sample(schema)
            if "ratings" in payload:
                payload.update(result())
            response = MagicMock()
            response.__enter__.return_value = response
            response.headers.get_content_type.return_value = "application/json"
            response.read.return_value = json.dumps(envelope(payload)).encode()
            return response

        with (
            patch.dict(os.environ, DEEPSEEK_API_KEY="fixture"),
            patch("providers.deepseek.build_opener") as factory,
            patch("agent.subprocess.run") as cli,
            patch("agent.skill", return_value=""),
        ):
            factory.return_value.open.side_effect = handle
            t.poll(self.repo)
            t.drain(self.repo)
            cli.assert_not_called()
        self.assertEqual(
            t.db.execute("SELECT status,session_id FROM tasks").fetchone(),
            ("done", None),
        )
        self.assertEqual(
            t.db.execute("SELECT model FROM review_sessions").fetchone(),
            ("deepseek-flash",),
        )
        self.assertEqual(
            t.db.execute("SELECT count(*) FROM pr_sessions").fetchone()[0], 0
        )
        data = json.loads(t.db.execute("select data from telemetry").fetchone()[0])
        self.assertEqual(data["input_tokens"], 200)
        self.assertEqual(data["cached_input_tokens"], 80)

    def test_cli_remote_cli(self):
        sid, _ = self.step("cli", "review", result(F))
        c = check("R1-1", "fixed")
        native, history = self.step("ds", "recheck", dict(result(), followup=[c]), [c])
        self.assertIsNone(native)
        self.assertIn("R1-1", history["archive"])
        resumed, final = self.step("cli", "recheck", result())
        self.assertEqual(sid, resumed)
        self.assertEqual(self.inputs[-1]["sync"]["changes"], {"R1-1": "fixed"})
        self.assertEqual(final["round"], 3)
        self.assertEqual(final["parent_rev"], 2)
        self.assertEqual(
            self.t.db.execute("SELECT count(*) FROM agent_bindings").fetchone()[0], 2
        )

    def test_stateless_first(self):
        sid, first = self.step("ds", "review", result(F))
        self.assertIsNone(sid)
        self.assertEqual(first["origins"]["R1-1"], ["0", "old"])
        self.step("cli", "recheck", dict(result(), followup=[check("R1-1", "open")]))
        self.assertIn("R1-1", self.inputs[-1]["open"])
        _, third = self.step(
            "ds", "recheck", dict(result(), followup=[check("R1-1", "open")])
        )
        self.assertEqual(third["round"], 3)
        self.assertEqual(len(self.sids), 1)

    def test_fresh_generation(self):
        sid, _ = self.step("cli", "review", result())
        self.step("ds", "review fresh", result())
        self.assertEqual(self.inputs[-1], {})
        next_sid, _ = self.step("cli", "recheck", result())
        self.assertNotEqual(sid, next_sid)

    def test_partial_fresh(self):
        sid, _ = self.step("cli", "review", result())
        self.step("ds", "review fresh", dict(result(), partial=True))
        resumed, last = self.step("cli", "recheck", result())
        self.assertEqual(sid, resumed)
        self.assertEqual(last["round"], 3)

    def test_recover_published_task(self):
        saved = []

        def lost(n, body):
            saved.append(dict(body=body))
            raise TimeoutError()

        self.repo.post = lost
        self.step("ds", "review", result(F), fail=True)
        self.assertEqual(state.head(self.t.db, Fake.key, 1)[0], 0)
        self.repo.comments = lambda n: saved
        with self.t.db:
            self.t.db.execute("UPDATE tasks SET ready=0")
        with patch.object(deepseek, "invoke") as model:
            self.t.drain(self.repo)
            model.assert_not_called()
        self.assertEqual(len(saved), 1)
        self.assertEqual(state.head(self.t.db, Fake.key, 1)[0], 1)

    def test_stale_after_lost_ack(self):
        saved = []

        def lost(n, body):
            saved.append(dict(body=body))
            raise TimeoutError()

        self.repo.post = lost
        self.step("ds", "review", result(F), fail=True)
        self.repo.version = "next"
        self.repo.comments = lambda n: saved
        with self.t.db:
            self.t.db.execute("UPDATE tasks SET ready=0")
        self.t.drain(self.repo)
        self.assertEqual(
            self.t.db.execute("SELECT status FROM tasks").fetchone()[0], "stale"
        )
        self.assertEqual(state.head(self.t.db, Fake.key, 1)[0], 0)

    def test_failed_resume(self):
        sid, _ = self.step("cli", "review", result())
        self.step("cli", "recheck", result(), fail=True)
        self.assertEqual(self.sids[-1], sid)
        self.assertEqual(
            self.t.db.execute("SELECT status FROM agent_bindings").fetchone()[0],
            "dirty",
        )
        self.assertEqual(state.head(self.t.db, Fake.key, 1)[0], 1)


class Migration(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src = Path(tmp.name) / "source.sqlite"
        self.dst = self.src.with_name("target.sqlite")
        self.db = sqlite3.connect(self.src)
        self.addCleanup(self.db.close)
        self.db.executescript("""PRAGMA user_version=6;
        CREATE TABLE tasks(repo,pr,cmd,status,baseline,review_json,session_id,inline_json,task_id,sha,base,completed);
        CREATE TABLE telemetry(repo,task_id,data);
        CREATE TABLE observations(repo);
        CREATE TABLE scans(repo);
        CREATE TABLE cooldown(scope);""")
        self.sid = str(uuid4())
        self.add("review", 1, self.sid, None)
        self.add("recheck", 2, self.sid, 0)
        self.add("review fresh", 3, str(uuid4()), 0)

    def add(self, cmd, n, sid, baseline, pr=1):
        raw = json.dumps(dict(round=n, head=str(n), open={}, checks={}, base="b"))
        with self.db:
            self.db.execute(
                "insert into tasks values('r',?,?,'done',?,?,?,'[]',?,?, 'b',?)",
                (pr, cmd, baseline, raw, sid, str(n), str(n), n),
            )

    def test_repeat(self):
        before = tools.manifest(self.db)
        self.assertEqual(
            tools.run("prepare", self.src, self.dst),
            tools.run("prepare", self.src, self.dst),
        )
        self.assertEqual(tools.manifest(self.db), before)
        db = sqlite3.connect(self.dst)
        self.addCleanup(db.close)
        self.assertEqual(state.head(db, "r", 1), (2, "2", 3, "1", 0))
        self.assertEqual(state.binding(db, "r", 1, "new", True)[2], self.sid)
        with db:
            db.execute("update agent_bindings set synced_rev=99")
        with self.assertRaises(ValueError):
            tools.run("verify", self.src, self.dst)

    def test_bad_uuid(self):
        self.add("review", 4, "bad", 1)
        tools.run("prepare", self.src, self.dst)
        db = sqlite3.connect(self.dst)
        self.addCleanup(db.close)
        self.assertIsNone(state.binding(db, "r", 1, "new", True)[2])

    def test_rehearsal(self):
        from migration.rehearse import rehearse

        before = tools.manifest(self.db)
        self.assertTrue(rehearse(self.src)["rollback_verified"])
        self.assertEqual(before, tools.manifest(self.db))

    def test_frozen_roundtrip(self):
        self.db.execute("PRAGMA journal_mode=WAL")
        self.add("review", 4, self.sid, 1)
        frozen = self.src.with_name("frozen.sqlite")
        rollback = self.src.with_name("rollback.sqlite")
        tools.run("freeze", self.src, frozen)
        tools.run("prepare", frozen, self.dst)
        tools.run("export_v6", self.dst, rollback)
        restored = tools.readonly(rollback)
        self.addCleanup(restored.close)
        self.assertEqual(tools.manifest(restored), tools.manifest(self.db))
        self.assertEqual(restored.execute("pragma user_version").fetchone()[0], 6)
        with self.assertRaises(FileExistsError):
            tools.run("freeze", self.src, frozen)

    def test_no_stateless_downgrade(self):
        self.add("review", 4, None, 1)
        tools.run("prepare", self.src, self.dst)
        rollback = self.src.with_name("rollback.sqlite")
        with self.assertRaises(ValueError):
            tools.run("export_v6", self.dst, rollback)
        self.assertFalse(rollback.exists())

    def test_bad_json(self):
        with self.db:
            self.db.execute("UPDATE tasks SET review_json='{}' WHERE task_id='1'")
        with self.assertRaises(ValueError):
            tools.run("prepare", self.src, self.dst)
        self.assertFalse(self.dst.exists())

    def test_no_orphan_target(self):
        Path(str(self.dst) + "-wal").touch()
        with self.assertRaises(ValueError):
            tools.run("prepare", self.src, self.dst)
        self.assertFalse(self.dst.exists())

    def test_ambiguous(self):
        self.add("review", 4, self.sid, 1, pr=2)
        with self.assertRaises(ValueError):
            tools.run("prepare", self.src, self.dst)
        self.assertFalse(self.dst.exists())

    def test_refuse_source(self):
        with self.assertRaises(ValueError):
            tools.run("prepare", self.src, self.src)
        with self.assertRaises(RuntimeError):
            Twin(self.src, "bot")
        self.assertEqual(self.db.execute("PRAGMA user_version").fetchone()[0], 6)
