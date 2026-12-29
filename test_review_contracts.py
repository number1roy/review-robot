"""Offline regression tests for the boundaries between the host, API and reviewer."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import agent
import claim_evidence as ce
import planning
from platforms import Repo
from regression_fixtures import evidence, module_reply
from test_scheduler import Fake
from test_v6 import result
from twin import Twin


class Platform(TestCase):
    def test_nested_flags(self):
        for key in ("too_large", "collapsed", "truncated"):
            for inside in (True, False):
                for value in (True, "true", 1, "1"):
                    with self.subTest(key=key, inside=inside, value=value):
                        row = dict(filename="x", patch=dict(diff="+partial"))
                        row[key] = False
                        row["patch"][key] = False
                        (row["patch"] if inside else row)[key] = value
                        files, manifest = planning.select([row], 1, 100, 1)
                        self.assertFalse(files)
                        self.assertEqual(manifest[0]["reason"], "truncated")

    def test_complete_shapes(self):
        for patch_data in (
            "+x",
            dict(diff="+x", too_large=False),
            dict(diff="+x", collapsed="0"),
            dict(diff="+x", truncated="false"),
        ):
            with self.subTest(patch_data=patch_data):
                files, _ = planning.select(
                    [dict(filename="x", patch=patch_data)], 1, 2, 1
                )
                self.assertEqual(files, [dict(path="x", diff="+x")])

    def test_missing_and_bad_patch(self):
        for value in (None, "", {}, dict(diff=1), dict(diff=[])):
            with self.subTest(value=value):
                files, manifest = planning.select(
                    [dict(filename="x", patch=value)], 1, 50, 1
                )
                self.assertFalse(files)
                self.assertEqual(manifest[0]["reason"], "missing")


class GitCodeFlow(TestCase):
    """Real queue -> Repo responses -> file scope -> model packet -> audit and comment."""

    def run_case(self, mode):
        head, base = "b" * 40, "a" * 40
        r = Fake()
        r.head = Repo.head.__get__(r)
        r.changes = Repo.changes.__get__(r)
        r.slug = "Ascend/MindIE-SD"
        r.post = Mock()
        r.scan = lambda *args: [
            (
                1242,
                dict(
                    id="123",
                    body="@bot score",
                    user=dict(id=7),
                    created_at="2099-01-01T00:00:00Z",
                ),
            )
        ]

        def api(route, **kw):
            if route == "/pulls/1242":
                return dict(
                    state="open",
                    head=dict(sha=head),
                    base=dict(sha=base),
                    diff_refs=dict(base_sha=base),
                    body="共修改 3 个文件",
                )
            if route.endswith("/files"):
                return [
                    dict(filename="a.md", patch=dict(diff="+ok")),
                    dict(
                        filename="b.md",
                        patch=dict(diff="+b", too_large=mode == "truncated"),
                    ),
                ]
            if route.startswith("/git/trees/"):
                sha = route.split("/")[-1]
                if mode == "offline":
                    raise OSError()
                paths = ["a.md", "b.md"]
                if mode == "missing":
                    paths.append("c.md")
                if mode == "swapped":
                    paths = ["a.md", "other.md"]
                rows = [
                    dict(path=p, mode="100644", type="blob", sha=sha) for p in paths
                ]
                return dict(sha=sha, tree=rows, truncated=mode == "incomplete")
            if route.startswith("/contents/"):
                raise OSError()
            raise AssertionError(route)

        r.api = Mock(side_effect=api)
        t = Twin(":memory:", "bot", True, agent.review)
        self.addCleanup(t.db.close)
        packets = []

        def invoke(prompt, path, schema):
            if schema == "route.json":
                return dict(operators=[], topics=[], uncertain=False)
            self.assertEqual(schema, "schema.json")
            packets.append(json.loads(prompt.splitlines()[-1])["pr"])
            return result()

        with patch.object(agent, "invoke", invoke):
            t.poll(r)
            t.drain(r)
        r.post.assert_called_once()
        status, answer, artifact = t.db.execute(
            "select status,answer,artifact from tasks"
        ).fetchone()
        self.assertEqual(status, "done")
        self.assertEqual(answer, r.post.call_args.args[1])
        self.assertEqual(len(packets), 1)
        p = packets[0]
        if mode == "verified":
            self.assertIn("tree_audit", p["context"])
            self.assertEqual(p["context"]["tree_audit"]["status"], "verified")
            self.assertEqual(p["file_scope"]["status"], "verified")
            self.assertEqual(json.loads(artifact)["points"], 100)
            self.assertIn("100/100", answer)
        else:
            self.assertIsNone(json.loads(artifact)["points"])
            self.assertIn("暂不评分", answer)
            self.assertNotIn("100/100", answer)
        return p

    def test_tree_connected(self):
        self.run_case("verified")

    def test_missing_path(self):
        self.assertEqual(
            self.run_case("missing")["context"]["tree_audit"]["missing"], ["c.md"]
        )

    def test_same_size_wrong_paths(self):
        self.assertEqual(
            self.run_case("swapped")["context"]["tree_audit"]["extra"], ["b.md"]
        )

    def test_nested_truncation(self):
        self.assertEqual(self.run_case("truncated")["skipped"], 1)

    def test_failed_tree(self):
        for mode in ("offline", "incomplete"):
            with self.subTest(mode=mode):
                self.assertEqual(
                    self.run_case(mode)["context"]["tree_audit"]["status"],
                    "unavailable",
                )


class ModuleContract(TestCase):
    def test_schema(self):
        schema = json.loads((agent.ROOT / "module.json").read_text())
        self.assertEqual(set(schema["required"]), set(module_reply()))
        self.assertEqual(set(schema["properties"]), set(module_reply()))
        self.assertFalse(schema["additionalProperties"])
        for name in ("missing_diffs", "documentation_checks"):
            self.assertEqual(schema["properties"][name]["type"], "array")
            self.assertEqual(schema["properties"][name]["items"]["type"], "string")
        self.assertEqual(
            set(schema["properties"]["documentation_checks"]["items"]["enum"]),
            {"build", "render", "links", "scan", "ci"},
        )

    def execute(self, reply):
        def cli(cmd, **kw):
            self.assertEqual(
                Path(cmd[cmd.index("--output-schema") + 1]).name, "module.json"
            )
            Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(reply))
            return SimpleNamespace(returncode=0, stdout="")

        with patch.object(agent.subprocess, "run", cli):
            return agent.invoke("", "/usr/bin/true", "module.json")

    def test_valid(self):
        reply = module_reply(missing_diffs=["foo.py"], documentation_checks=["build"])
        self.assertEqual(self.execute(reply), reply)

    def test_missing_field(self):
        for k in module_reply():
            reply = module_reply()
            del reply[k]
            with self.subTest(k=k), self.assertRaises(ValueError):
                self.execute(reply)

    def test_wrong_field(self):
        for key, value in [
            ("gap", None),
            ("contracts", []),
            ("extra", True),
            ("findings", {}),
            ("missing_diffs", "foo.py"),
            ("missing_diffs", [""]),
            ("documentation_checks", ["unknown"]),
            ("documentation_checks", [None]),
        ]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                self.execute(module_reply(**{key: value}))


class Limits(TestCase):
    def test_unique_previous_quote(self):
        found, local, bad = ce.locate_quotes(
            ["14 passed"], "", "# 14 passed\nBUILD_RC=0", 12, "BUILD_RC=0"
        )
        self.assertFalse(bad)
        self.assertFalse(local)
        self.assertEqual(found, {"14 passed": dict(source="body", offset=2)})

    def test_eight_chunk_limit(self):
        for n in (7, 8, 9):
            with self.subTest(chunks=n):
                call = Mock(return_value=evidence("abcd"))
                body = "abcd" * (9000 * n)
                notes, read = ce.summarize(body, "", call, "auto", None, 100000, 50000)
                self.assertEqual(
                    (len(notes), read, call.call_count),
                    (min(n, 8), 36000 * min(n, 8), min(n, 8)),
                )

    def test_repair_offset(self):
        prefix = "previous quote\n"
        tail = "actual 24.5 ms, baseline 28.1 ms"
        replies = [
            evidence("previous quote"),
            evidence("actual 24.5", "invented"),
            evidence("baseline 28.1"),
        ]
        with patch.object(ce, "parts", return_value=iter([prefix, tail])):
            notes, read = ce.summarize(
                prefix + tail,
                "",
                Mock(side_effect=replies),
                "auto",
                None,
                100000,
                10000,
            )
        self.assertEqual(read, len(prefix + tail))
        self.assertIn("baseline 28.1", notes[1]["quotes"])
        for note in notes:
            for q, origin in zip(note["quotes"], note["quote_origins"]):
                self.assertEqual(origin["offset"], (prefix + tail).index(q))

    def test_cap_blocks_grade(self):
        with patch.object(
            agent, "invoke", side_effect=[evidence("abcd")] * 8 + [result()]
        ) as call:
            text = agent.review(
                dict(
                    files=[dict(path="x", diff="+x")],
                    snapshot=dict(body="abcd" * 72001),
                )
            )
        self.assertEqual(call.call_count, 9)
        self.assertIn("暂不评分", text)

    def test_budget_exact_boundary(self):
        cost = ce.estimate("abcd") + 2400
        for allowance in (0, 1):
            call = Mock(return_value=evidence("abcd"))
            stats = dict(calls=0, token_budget=cost + allowance)
            _, read = ce.summarize("abcd", "", call, "auto", stats, 100000, 10000)
            self.assertEqual(read, 4 * allowance)


class ReplayTool(TestCase):
    def test_replay_uses_offline_mock_only(self):
        from scripts import replay_pr as runner

        body = "baseline 100 ms\n" * 70
        data = dict(
            pr=1244,
            head="a" * 40,
            command="review fresh",
            snapshot=dict(body=body, title="test"),
            files=[dict(path="a.md", diff="+x")],
            skipped=0,
        )

        def invoke(prompt, path, schema):
            stats = agent.usage.get()
            stats["calls"] += 1
            if schema == "evidence_batch.json":
                stage = stats.setdefault("stages", {}).setdefault(
                    "evidence_batch", {"calls": 0}
                )
                stage["calls"] += 1
                return evidence(
                    json.loads(prompt.splitlines()[-1])["text"].strip()[:18]
                )
            self.assertEqual(schema, "schema.json")
            return result()

        with patch.object(agent, "invoke", invoke), patch("builtins.print"):
            full = runner.replay(data, False)
            split = runner.replay(data, True)
        self.assertEqual(full, split)
        self.assertEqual(full[0], 100)
        self.assertNotIn("_quality", data)

    def test_reject_changed_snapshot_before_review(self):
        from scripts import replay_pr as runner

        with (
            patch("sys.argv", ["replay_pr", "1244"]),
            patch.object(Path, "read_bytes", return_value=b"{}"),
            patch.object(runner, "replay") as review,
        ):
            with self.assertRaisesRegex(ValueError, "unrecognized snapshot"):
                runner.main()
            review.assert_not_called()

    def test_drift_is_reported(self):
        import hashlib
        from scripts import replay_pr as runner

        full = (90, ["3", "3", "3", "2", "3"], "建议合入")
        for split, fail in [
            (full, False),
            ((90, full[1], "需人工确认"), True),
            ((90, ["3", "3", "2", "3", "3"], full[-1]), True),
            ((83, full[1], full[-1]), True),
        ]:
            with (
                self.subTest(split=split),
                patch("sys.argv", ["replay_pr", "1244"]),
                patch.object(Path, "read_bytes", return_value=b"{}"),
                patch.dict(runner.PINS, {1244: hashlib.sha256(b"{}").hexdigest()}),
                patch.object(runner, "replay", side_effect=[full, split]),
                patch("builtins.print") as output,
            ):
                if fail:
                    with self.assertRaisesRegex(SystemExit, "Rating drift"):
                        runner.main()
                else:
                    runner.main()
                    output.assert_not_called()
