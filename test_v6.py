import copy
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

import agent
import context
import events
import metrics
import quality_gate
from options import options
from platforms import Repo
from review_memory import Memory
from test_inline import DIFF, issue
from test_scheduler import Fake
from test_twin import comment
from twin import Twin, command
from verification.engine import Engine
from verification.registry import evaluate
from verification.workspace import safe

NOW = "2099-01-02T00:00:00Z"
HEAD = "a" * 40


def finding(**kw):
    f = issue(
        category="correctness",
        trigger="input",
        impact="failure",
        root="bad-call",
        introduced_by_pr=True,
        design_conflict=False,
        complex=False,
        value="high",
        verification="none",
        arguments="{}",
    )
    f.update(kw)
    return f


def result(*findings):
    return dict(
        findings=list(findings),
        partial=False,
        gap="",
        followup=[],
        ratings=[dict(value="3", refs=[], details=[], evidence="") for _ in range(5)],
    )


class Events(TestCase):
    def setUp(self):
        self.t = Twin(":memory:", "alex-ai", True, Mock(return_value="ok"))
        self.addCleanup(self.t.db.close)
        self.rows = [comment(12, "@wrong recheck")]
        self.pr = dict(number=12, updated_at=NOW, notes=1)
        self.posts = []

    def api(self, url, body=None, **params):
        if body:
            self.posts.append(body["body"])
            return {"id": 99}
        if url == "/pulls":
            return [self.pr]
        if url.endswith("/comments"):
            return self.rows
        if url.endswith("/files"):
            return [dict(filename="test.py", patch="+a")]
        if url == "/pulls/12":
            return dict(state="open", head={"sha": "abc"})
        raise AssertionError(url)

    def setup_platform(self, platform):
        with patch.dict(os.environ, GITHUB_TOKEN="fake", GITCODE_TOKEN="fake"):
            self.r = Repo(dict(platform=platform, repo="a/b", allowed_ids=["7"]))
        self.r.api = self.api

    def cycle(self):
        self.t.poll(self.r)
        self.t.drain(self.r)

    def changes(self):
        self.cycle()
        self.rows[0].update(updated_at=NOW, body="@alex-ai recheck")
        self.cycle()
        self.cycle()
        self.rows[0]["body"] = " @alex-ai  RECHECK "
        self.cycle()
        self.assertEqual(len(self.posts), 1)
        self.rows[0]["body"] = "@alex-ai review fresh"
        self.cycle()
        self.rows[0]["body"] = "hello"
        self.cycle()
        self.rows[0]["body"] = "@alex-ai recheck"
        self.cycle()
        self.assertEqual(len(self.posts), 2)
        self.assertNotEqual(self.posts[0], self.posts[1])
        self.assertEqual(
            self.t.db.execute(
                "select count(distinct cid),count(distinct task_id) from tasks"
            ).fetchone(),
            (1, 2),
        )

    def test_gitcode_edit(self):
        self.setup_platform("gitcode")
        self.changes()

    def test_github_edit(self):
        self.setup_platform("github")
        self.changes()

    def test_no_replay_of_older_event(self):
        self.setup_platform("github")
        self.rows[0].update(updated_at=NOW, body="@alex-ai help")
        self.cycle()
        self.rows[0].update(updated_at="2099-01-01T00:02:00Z", body="@alex-ai review")
        self.cycle()
        self.assertEqual(len(self.posts), 1)
        self.t.run.assert_not_called()

    def test_deleted_before_execution(self):
        self.setup_platform("gitcode")
        self.rows[0].update(body="@alex-ai review")
        self.t.poll(self.r)
        self.rows.clear()
        self.t.drain(self.r)
        self.t.run.assert_not_called()
        self.assertEqual(self.t.db.execute("select status from tasks").fetchone()[0], "superseded")

    def test_revoked_edit(self):
        self.setup_platform("github")
        self.cycle()
        self.rows[0].update(updated_at=NOW, body="@alex-ai review")
        self.t.poll(self.r)
        self.r.allowed = {"99"}
        self.t.drain(self.r)
        self.assertFalse(self.posts)

    def test_old_edit(self):
        self.setup_platform("gitcode")
        self.rows[0].update(
            created_at="2020-01-01T00:00:00Z",
            updated_at="2020-01-02T00:00:00Z",
            body="@alex-ai recheck",
        )
        self.cycle()
        self.assertFalse(self.posts)

    def test_parser(self):
        self.assertEqual(command("bot", "@BOT   review\t fresh"), "review fresh")
        for text in (
            "@bot fresh",
            "> @bot review fresh",
            "@bot review fresh now",
            "@bot review\nfresh",
        ):
            self.assertIsNone(command("bot", text))

    def test_v5_upgrade(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""CREATE TABLE tasks(repo TEXT,cid TEXT,pr INTEGER,cmd TEXT,inline_json TEXT,
          PRIMARY KEY(repo,cid));INSERT INTO tasks VALUES('a','123',1,'review','receipt');""")
        events.migrate(db)
        events.migrate(db)
        self.assertEqual(
            db.execute("select cid,task_id,inline_json from tasks").fetchone(),
            ("123", "123", "receipt"),
        )


class Sessions(TestCase):
    def setUp(self):
        d = TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.t = Twin(Path(d.name) / "t.sqlite", "bot", True)
        self.addCleanup(self.t.db.close)
        self.r = Fake()
        self.r.key = "local:example/pr"
        self.ids = []
        self.response = result()
        self.requests = []

        def stub(prompt, path, schema):
            self.requests.append(json.loads(prompt.splitlines()[-1]))
            m = agent.review_memory.current.get()
            m.sid = m.sid or str(uuid4())
            self.ids.append((m.sid, m.directory))
            return copy.deepcopy(self.response)

        patcher = patch("agent.invoke", stub)
        patcher.start()
        self.addCleanup(patcher.stop)

    def send(self, cmd):
        self.r.requests.append((1, cmd))
        self.t.poll(self.r)
        self.t.drain(self.r)
        return self.t.db.execute(
            "select status,baseline from tasks order by rowid desc limit 1"
        ).fetchone()

    def test_fresh(self):
        self.send("review")
        self.assertEqual(self.send("review fresh"), ("done", 1))
        self.assertNotEqual(self.ids[0], self.ids[1])
        self.assertEqual(self.requests[1]["previous"], {})
        self.send("recheck")
        self.assertEqual(self.ids[1], self.ids[-1])
        self.assertEqual(self.send("review")[0], "duplicate")
        self.assertEqual(len(self.ids), 3)

    def test_partial_fresh_keeps_baseline(self):
        self.send("review")
        self.response["partial"] = True
        self.assertEqual(self.send("review fresh"), ("done", 0))
        self.response["partial"] = False
        self.send("recheck")
        self.assertEqual(self.ids[0], self.ids[-1])
        self.assertEqual(
            self.t.db.execute("select session_id from pr_sessions").fetchone()[0], self.ids[0][0]
        )

    def test_failed_fresh(self):
        self.send("review")
        with patch("agent.invoke", side_effect=TimeoutError):
            self.assertEqual(self.send("review fresh")[0], "pending")
        self.assertEqual(
            self.t.db.execute("select session_id from pr_sessions").fetchone()[0], self.ids[0][0]
        )

    def test_metrics(self):
        self.send("review")
        self.assertEqual(metrics.aggregate(self.t.db)["prs"], 1)

    def test_states(self):
        keys = ["fixed", "false_positive", "obsolete", "regressed", "unknown", "open"]
        m = Memory(Path("."), {"open": {k: "issue" for k in keys}})
        a = result()
        a["followup"] = [dict(id=k, status=k, evidence="source") for k in keys]
        m.record({"head": HEAD}, a, None, [], True)
        self.assertEqual(set(m.result["archive"]), set(keys[:3]))
        self.assertEqual(set(m.result["open"]), set(keys[3:]))


class Gate(TestCase):
    def setUp(self):
        self.data = dict(files=[dict(path="kernel.py", diff=DIFF)], head=HEAD, command="recheck")
        self.engine = Engine(self.data, options())
        self.prior = {}
        self.invoke = Mock(return_value=dict(checks=[dict(id="N1", status="open", evidence="proven")]))

    def apply(self, a):
        quality_gate.apply(a, self.data, self.prior, self.engine, self.invoke, "auto", {}, [])
        return a

    def test_low(self):
        a = result(finding(value="low", severity="P3", category="style"))
        a["ratings"][4].update(value="2", refs=["N1"], evidence="style")
        self.apply(a)
        self.assertEqual(a["findings"], [])
        self.assertEqual(a["ratings"][4]["value"], "3")
        self.invoke.assert_not_called()

    def test_real_p3(self):
        a = self.apply(result(finding(severity="P3", impact="wrong target", category="documentation")))
        self.assertTrue(a["findings"])
        self.invoke.assert_not_called()

    def test_confirm(self):
        self.assertTrue(self.apply(result(finding()))["findings"])
        self.assertEqual(self.invoke.call_args.args[2], "verify.json")

    def test_refuted(self):
        self.invoke.return_value["checks"][0]["status"] = "false_positive"
        self.assertFalse(self.apply(result(finding()))["findings"])

    def test_unverified(self):
        self.invoke.return_value["checks"] = []
        a = self.apply(result(finding()))
        self.assertTrue(a["partial"])
        self.assertFalse(a["findings"])

    def test_merge(self):
        a = self.apply(result(finding(), finding(line=4, code="more()")))
        self.assertEqual(len(a["findings"]), 1)

    def test_independent_causes(self):
        a = self.apply(result(finding(), finding(root="different", severity="P3", title="different")))
        self.assertEqual(len(a["findings"]), 2)

    def test_regression(self):
        first = self.apply(result(finding()))
        self.prior = {"roots": {first["roots"]["1"]: "R1-1"}, "archive": {"R1-1": {"status": "fixed"}}}
        second = self.apply(result(finding()))
        self.assertEqual(second["regressions"], {"1": "R1-1"})

    def test_contradiction(self):
        self.prior = {"open": {"R1-1": "P1 issue"}}
        a = result()
        a["followup"] = [dict(id="R1-1", status="open", evidence="未发现违反要求的证据")]
        self.invoke.return_value = {
            "checks": [dict(id="R1-1", status="false_positive", evidence="符合验收要求")]
        }
        self.assertEqual(self.apply(a)["followup"][0]["status"], "false_positive")

    def test_issue_scope(self):
        repo = Mock(github=False, slug="Org/Repo")
        meta = dict(
            body="Fix part of #652 https://gitcode.com/Org/Repo/issues/652 https://evil.example/issues/10 !88"
        )
        self.assertEqual(context.references(repo, meta), [("issues", 652), ("pulls", 88)])

    def test_safe_paths(self):
        for path in ("/etc/hosts", "../x", "dir/../target", "file://a", ".git/config", "x\\z", "%2e"):
            self.assertFalse(safe(path))
        self.assertFalse(context.permitted(".env.local"))


class Validators(TestCase):
    def check(self, name, text, **kwargs):
        return evaluate(
            dict(validator=name, path="a", **kwargs), {"a": text, "b": "def f(count): pass"}
        )["result"]

    def test_ast(self):
        self.assertEqual(
            self.check("python", "def f(a,b): pass\nf(1)", op="arity", symbol="f", line=2), "confirmed"
        )
        self.assertEqual(
            self.check("python", "def f(a,*b): pass\nf(1)", op="arity", symbol="f", line=2),
            "inconclusive",
        )
        self.assertEqual(
            self.check("python", "def f(): pass", op="docstring", symbol="f", expected=False), "refuted"
        )

    def test_yaml(self):
        self.assertEqual(self.check("yaml", "a: 1\na: 2"), "confirmed")
        self.assertEqual(self.check("yaml", "a: [1]", keys=["a", 0], expected=1), "refuted")
        self.assertEqual(self.check("yaml", "!!python/object:abc {}"), "inconclusive")

    def test_regex(self):
        self.assertEqual(self.check("regex", "^a", pattern="^a", input="b", expected=True), "confirmed")

    def test_reference(self):
        self.assertEqual(self.check("reference", "b", target="b"), "refuted")
        self.assertEqual(self.check("reference", "c", target="c"), "inconclusive")

    def test_dependency(self):
        self.assertEqual(
            self.check("dependency", "abc>=1\nabc<1", requirements=["abc>=1", "abc<1"]), "confirmed"
        )
        self.assertEqual(
            self.check("dependency", "abc>=1\nabc<2", requirements=["abc>=1", "abc<2"]), "refuted"
        )

    def test_documentation(self):
        self.assertEqual(
            self.check(
                "documentation", "f(items)", source="b", symbol="f", op="signature", parameter="items"
            ),
            "confirmed",
        )

    def test_operator(self):
        for n in (255, 1024, 1025, 1279):
            self.assertEqual(
                self.check("operator", "op", op="tail", values=[n, 256]),
                "confirmed" if n % 256 else "refuted",
            )

    def test_worker(self):
        e = Engine(dict(head=HEAD, context={"head": {"a": "^a"}}), options())
        self.assertEqual(
            e.run("N1", dict(path="a", validator="regex", input="a", pattern="^a", expected=True))[
                "result"
            ],
            "refuted",
        )
        self.assertEqual(e.run("N1", dict(path="a", validator="shell"))["result"], "inconclusive")

    def test_timeout(self):
        e = Engine(dict(head=HEAD, context={"head": {"a": "(a+)+$"}}), options())
        e.opts["timeout_per_check"] = 0.2
        status = e.run(
            "N1",
            dict(path="a", validator="regex", input="a" * 80 + "!", pattern="(a+)+$", expected=True),
        )
        self.assertEqual(status["result"], "error")

    def test_1182(self):
        prefix = ".agents/skills/profiling-collect/scripts/"
        for base in (True, False):
            cfg = {
                "exclude": r"^\.agents/|^LICENSES/|\.(html|csv|svg)$"
                if base
                else r"^LICENSES/|\.(html|csv|svg)$",
                "repos": [
                    dict(
                        repo="local",
                        hooks=[
                            dict(id="out", files="^" + re_escape(prefix) + r"check_output\.py$"),
                            dict(
                                id="collect",
                                files="^" + re_escape(prefix) + r"(collect_profile|check_output)\.py$",
                            ),
                        ],
                    )
                ],
            }
            for stem in ("check_output", "collect_profile", "collect_patch_template"):
                for hook in ("out", "collect"):
                    expected = not base and (
                        stem == "check_output" or stem == "collect_profile" and hook == "collect"
                    )
                    self.assertEqual(
                        self.check(
                            "precommit",
                            json.dumps(cfg),
                            hook=hook,
                            input=prefix + stem + ".py",
                            expected=expected,
                        ),
                        "refuted",
                    )


from re import escape as re_escape


class Regression(TestCase):
    def test_pyproject(self):
        path = "pyproject.toml"
        value = evaluate(
            dict(validator="dependency", path=path, requirements=["foo>=3", "foo<2"]),
            {path: '[project]\ndependencies = ["foo>=3","foo<2"]'},
        )
        self.assertEqual(value["result"], "confirmed")

    def test_changed_issue_cache(self):
        import reports

        a = reports.fingerprint("score", HEAD, dict(related_hash="original"))
        b = reports.fingerprint("score", HEAD, dict(related_hash="edited"))
        self.assertNotEqual(a, b)

    def test_fork_access_is_scoped(self):
        r = Mock(github=True, slug="Org/Repo")
        r.api.return_value = {"body": "Fixes #777", "state": "open"}
        self.assertEqual(
            len(
                context.lookup(
                    r, {"body": "Fixes #99 https://github.com/Other/Repo/issues/222"}, options()
                )
            ),
            1,
        )
        r.api.assert_called_once_with("/issues/99")

    def test_removed_deduction(self):
        a = result()
        a["ratings"][1].update(value="1", refs=["R1-1"], evidence="old")
        quality_gate.grade(a, {}, dict({"R1-1": {"status": "false_positive"}}), set())
        self.assertEqual(a["ratings"][1]["value"], "3")
        self.assertFalse(a["ratings"][1]["refs"])

    def test_unknown_does_not_block_local_fix(self):
        m = Memory(Path("."), {"open": {"R1-1": "error", "R1-2": "error"}})
        a = result()
        a["followup"] = [dict(id="R1-1", status="fixed", evidence="location")]
        m.record({"head": HEAD}, a, None, [], True)
        self.assertEqual(m.result["checks"]["R1-1"]["status"], "fixed")
        self.assertEqual(m.result["checks"]["R1-2"]["status"], "unknown")

    def test_history_1182(self):
        old = dict(
            open={"R1-1": "P1 scope", "R1-2": "P3 redundant docstring", "R1-3": "P3 redundant comment"}
        )
        statuses = ["false_positive", "fixed", "fixed"]
        v = [
            dict(id=k, status=s, evidence="Issue #652 or current source")
            for k, s in zip(old["open"], statuses)
        ]
        a = result()
        a.update(partial=True, followup=v)
        data = dict(command="recheck", head=HEAD, files=[])
        quality_gate.apply(
            a, data, old, Engine(data, options()), Mock(return_value={"checks": v}), "auto", {}, []
        )
        m = Memory(Path("."), old)
        m.record(data, a, None, [], True)
        self.assertFalse(m.result["open"])
        self.assertEqual([c["status"] for c in m.result["checks"].values()], statuses)

    def test_untrusted_paths(self):
        r = Mock()
        for p in ["../private", "/abs", "bad%00", "x/.env.local", "folder/.git/config"]:
            with self.assertRaises(ValueError):
                context.read(r, p, HEAD, 100)
        r.api.assert_not_called()

    def test_missing_context(self):
        from urllib.error import HTTPError

        r = Mock()
        r.api.side_effect = HTTPError("", 404, "", {}, None)
        a = context.collect(
            r,
            dict(files=[dict(path="hello.py", diff="+x")], head=HEAD, snapshot={"base": "b" * 40}),
            options(),
            {},
            [],
        )
        self.assertFalse(a["missing"])
        self.assertTrue(a["unavailable"])

    def test_options(self):
        with self.assertRaises(ValueError):
            options({"local_verification": {"allow_untrusted_execution": True}})

    def test_deduction_conflict(self):
        a = result()
        a["ratings"][2].update(value="2", refs=["N1", "N2"], evidence="mixed")
        quality_gate.grade(a, {"N1": "N1"}, {}, set())
        self.assertEqual(a["ratings"][2]["value"], "unknown")


class ValidationBoundaries(TestCase):
    def test_missing_reference(self):
        a = result()
        a["ratings"][0].update(value="2", refs=["N987"], evidence="invalid reference")
        quality_gate.grade(a, {}, {}, set())
        self.assertEqual(a["ratings"][0]["value"], "unknown")

    def test_unknown_deduction(self):
        a = result()
        a["ratings"][1].update(value="1", refs=["R1-1"], evidence="unconfirmed")
        quality_gate.grade(a, {}, {"R1-1": {"status": "unknown"}}, set())
        self.assertEqual(a["ratings"][1]["value"], "unknown")

    def test_regression_is_not_a_new_issue(self):
        prior = {"round": 2, "archive": {"R1-1": {"status": "fixed", "issue": "bad"}}}
        m = Memory(Path("."), prior)
        a = dict(followup=[], findings=["bad"], regressions={"1": "R1-1"})
        m.record({"head": HEAD}, a, None, [], False)
        self.assertEqual(m.result["open"], {"R1-1": "bad"})
        self.assertEqual(m.result["checks"]["R1-1"]["status"], "regressed")

    def test_hostile_config(self):
        self.assertRaises(ValueError, options, {"local_verification": {"timeout_per_check": -1}})
