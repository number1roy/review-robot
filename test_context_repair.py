"""Regression cases for dependency scope, budgets, effective docs and calibrated reviews."""

import json
from unittest import TestCase
from unittest.mock import Mock, patch
import agent
import claim_evidence as ce
import context
import planning
import review_context
from options import options
from regression_fixtures import evidence, module_reply
from test_inline import DIFF
from test_v6 import finding, result, HEAD

OLD = "b" * 40
TIP = "c" * 40


def guide(path="examples/README.md", link="guide.md"):
    return dict(
        path=path,
        diff="@@ -0,0 +35 @@\n+| [部署](" + link + ") | Atlas 350/850，4 或 8 卡 |\n",
    )


def snapshot(*files):
    return dict(
        head=HEAD,
        snapshot=dict(merge_base=OLD, base=TIP, changed_files=len(files)),
        files=list(files),
        skipped=0,
    )


class References(TestCase):
    def setUp(self):
        self.repo = Mock(github=False, slug="org/repo")

    def test_trial_is_background(self):
        for sentence in (
            "Both passed validation in a trial merge with !1302.",
            "与 !1302 试合并验证通过。",
            "验证通过，!1302 可独立合入",
        ):
            with self.subTest(sentence=sentence):
                meta = dict(body="Fix part of #658\n" + sentence)
                self.assertEqual(
                    context.dependencies(self.repo, meta),
                    [("issues", 658, True), ("pulls", 1302, False)],
                )

    def test_strongest_reference_wins(self):
        meta = dict(body="trial merge with !22\nDepends on !22\n验证 #658\n背景 #90")
        self.assertEqual(
            context.dependencies(self.repo, meta),
            [("issues", 658, True), ("pulls", 22, True), ("issues", 90, False)],
        )

    def test_every_excess_dependency_recorded(self):
        self.repo.api.return_value = dict(body="pass")
        refs = context.lookup(
            self.repo,
            dict(body="Fixes #1 #2 #3 #4"),
            dict(options(), max_related_issues=1),
        )
        self.assertEqual([r["number"] for r in refs if r.get("unavailable")], [2, 3, 4])
        self.repo.api.assert_called_once()


class Allocation(TestCase):
    def prepare(self, packet, invoke, **settings):
        stats = dict(calls=0, max_model_calls=10, token_budget=350000)
        ce.prepare(packet, "", {}, dict(options(), **settings), stats, invoke, "auto")
        return stats["materials"]

    def test_later_dependency_reserved(self):
        # The diff fills the entire prompt before auxiliary evidence is allocated.
        packet = dict(
            snapshot=dict(body="x" * 40000),
            files=[dict(path="sample.py", diff="+" * 210000)],
            context=dict(related=[dict(body="测" * 2500, number=658)]),
        )
        reply = Mock(return_value=evidence("xxxx"))
        rows = self.prepare(packet, reply)
        self.assertLessEqual(rows[0]["budget"], 12000 - ce.estimate("测" * 2500))
        self.assertEqual(rows[1]["reason"], "full")
        self.assertEqual(packet["context"]["related"][0]["body"], "测" * 2500)

    def test_auxiliary_does_not_force_batch(self):
        packet = dict(
            pr=1110,
            snapshot=dict(body="x" * 8405),
            files=[dict(path="sample.py", diff="+" * 87336)],
            context=dict(
                head={"doc": "测" * 60000},
                related=[
                    dict(number=569, body="a" * 1529),
                    dict(number=658, body="验证" + "测" * 16697),
                    dict(number=1302, body="b" * 4729, required=False),
                ],
            ),
        )
        invoke = Mock()
        traces = self.prepare(packet, invoke)
        prompt = planning.fit_review("", packet, {}, [], False, 100000, {})
        sent = json.loads(prompt)["pr"]
        invoke.assert_not_called()
        self.assertEqual(sent["context"]["head"], {})
        self.assertEqual(len(sent["context"]["related"][1]["body"]), 16699)
        self.assertEqual([r["reviewed"] for r in traces], [8405, 1529, 16699, 4729])

    def test_unread_not_scored(self):
        packet = dict(
            snapshot=dict(body="ok"),
            context=dict(
                related=[
                    dict(number=658, body="问题" * 80000),
                    dict(number=569, body="a" * 160000),
                ]
            ),
        )
        rows = self.prepare(packet, Mock(side_effect=TimeoutError()))
        self.assertNotEqual(rows[1]["digest"], rows[2]["digest"])
        self.assertEqual(rows[1]["chunks"][0]["reason"], "model_error")
        self.assertEqual(rows[1]["chunks"][0]["attempts"], 1)
        self.assertNotIn("问题", str(rows))
        answer = result()
        ce.check(answer, packet, Mock(), "auto", None)
        self.assertEqual(answer["ratings"][3]["value"], "unknown")
        self.assertIn("#658", answer["ratings"][3]["evidence"])


class EffectiveContext(TestCase):
    def test_target_change(self):
        data = snapshot(guide(), guide("examples/README_EN.md"))

        def read(path, ref):
            self.assertEqual(path, "examples/guide.md")
            return "单机 8 卡" if ref == TIP else "Preview 4 卡"

        rows = review_context.contracts(data, {}, read, 500)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["text"], "单机 8 卡")
        self.assertEqual(rows[0]["ref"], TIP)
        self.assertEqual([a["line"] for a in rows[0]["anchors"]], [35, 35])

    def test_conflict_is_not_proof(self):
        for target in [None, "third"]:
            with self.subTest(target=target):
                rows = review_context.contracts(
                    snapshot(guide()),
                    {},
                    lambda p, r: {OLD: "old", TIP: target, HEAD: "source"}[r],
                    500,
                )
                self.assertEqual(rows[0]["side"], "uncertain")
                self.assertNotIn("text", rows[0])

    def test_no_false_target_claim(self):
        for versions in [("old", "head", "old"), ("old", "new", "new")]:
            rows = review_context.contracts(
                snapshot(guide()),
                {},
                lambda p, r: dict(zip([OLD, HEAD, TIP], versions))[r],
                500,
            )
            self.assertFalse(any(x["side"] == "target" for x in rows))
        fetch = Mock()
        review_context.contracts(
            snapshot(guide(link="https://example.org/old.md")), {}, fetch, 500
        )
        fetch.assert_not_called()

    def test_second_link_and_forwarding(self):
        unchanged = guide("examples/a.md", "first.md")
        changed = guide("examples/b.md", "second.md")
        sources = {
            "examples/first.md": ["旧指南"] * 3,
            "examples/second.md": ["旧指南", "旧指南", "[下一步](limits.md)"],
            "examples/limits.md": ["4 卡", "4 卡", "8 卡"],
        }
        seen = []

        def load(path, ref):
            seen.append(path)
            return sources[path][[OLD, HEAD, TIP].index(ref)]

        rows = review_context.contracts(snapshot(unchanged, changed), {}, load, 500)
        self.assertEqual([r["text"] for r in rows], ["[下一步](limits.md)", "8 卡"])
        self.assertEqual(len(seen), 9)

    def test_ambiguous_package(self):
        d = snapshot(dict(path="example.py", diff="+from pkg import call\n+call()"))
        load = Mock()
        self.assertEqual(
            review_context.contracts(
                d, dict.fromkeys(("pkg.py", "pkg/__init__.py"), "100644"), load, 1000
            ),
            [],
        )
        load.assert_not_called()

    def test_paginated_tree(self):
        d = snapshot(dict(path="example.py", diff="+from pkg import call\n+call()"))

        def api(route, **params):
            if route.startswith("/git/trees/"):
                paths = (
                    ["a" + str(n) for n in range(100)]
                    if params.get("page", 1) == 1
                    else ["pkg.py", "example.py"]
                )
                return dict(
                    sha=HEAD,
                    truncated=False,
                    tree=[
                        dict(path=p, type="blob", mode="100644", sha=HEAD)
                        for p in paths
                    ],
                )
            raise OSError()

        repo = Mock(github=False, api=api)
        with patch.object(context, "read", return_value="def call(): pass"):
            ctx = context.collect(repo, d, dict(options(), cache_context=False), {}, [])
        self.assertEqual(ctx["contracts"][0]["path"], "pkg.py")

    def test_alias_definition(self):
        files = {
            "lib/__init__.py": "from .original import real as run",
            "lib/original.py": "def real(arg):\n    return arg",
        }
        d = snapshot(
            dict(path="examples/a.py", diff="+from lib import run as alias\n+alias(1)")
        )
        rows = review_context.contracts(
            d, dict.fromkeys(files, "100644"), lambda p, r: files[p], 500
        )
        self.assertEqual(rows[0]["path"], "lib/original.py")
        self.assertEqual(rows[0]["anchors"][0]["symbol"], "alias")
        files["lib/original.py"] = "from lib import run as real"
        self.assertFalse(
            review_context.contracts(
                d, dict.fromkeys(files, "100644"), lambda p, r: files[p], 500
            )
        )

    def test_contract_proves_only_matching_head(self):
        check = dict(
            status="resolved",
            reason="定位到定义",
            conclusion="已确认契约",
            path="lib/a.py",
            line=45,
            code="def f():",
        )
        for side, ref, ok in [
            ("head", HEAD, True),
            ("head", OLD, False),
            ("target", TIP, False),
            ("uncertain", HEAD, False),
        ]:
            row = dict(
                side=side, ref=ref, path=check["path"], start=44, text="# doc\ndef f():"
            )
            packet = dict(files=[], context=dict(contracts=[row]), head=HEAD)
            self.assertEqual(planning.valid_resolution(check, packet), ok)

    def test_module_received_contract(self):
        first, second = guide(), guide("docs/index.md")
        row = dict(anchors=[dict(path=first["path"])], text="单机 8 卡")
        d = snapshot(first, second)
        d["context"] = dict(contracts=[row])
        invoke = Mock(side_effect=[module_reply(), module_reply()])
        planning.summarize(d, [[first], [second]], [], "", "auto", invoke)
        seen = [
            json.loads(x.args[0].splitlines()[-1])["context"].get("contracts")
            for x in invoke.call_args_list
        ]
        self.assertEqual(seen, [[row], []])

    def test_large_review_can_still_supplement(self):
        files = [dict(path=str(n) + ".py", diff="+x") for n in range(12)]
        d = snapshot(*files)
        paths = [f["path"] for f in files] + ["lib/core.py"]
        with (
            patch.object(
                context, "tree", return_value=(dict.fromkeys(paths, "100644"), True)
            ),
            patch.object(context, "read", return_value="abc\n" * 2000) as read,
        ):
            ctx = context.collect(
                Mock(), d, dict(options(), cache_context=False, max_context_files=10, max_extra_context_chars=60000), {}, []
            )
            extra = d["_supplement"]("lib/core.py")
            self.assertTrue(extra)
            self.assertLessEqual(read.call_count, 10)
            self.assertLessEqual(
                sum(map(len, ctx["head"].values()))
                + sum(len(x["text"]) for x in extra),
                60000,
            )


class Calibration(TestCase):
    def review(self, title, path, category, level, value):
        f = finding(path=path, severity=level, value=value, category=category)
        d = snapshot(dict(path=path, diff=DIFF))
        d["snapshot"]["title"] = title
        a = result(f)
        with (
            patch.object(agent, "invoke", return_value=a),
            patch.object(agent, "skill", return_value=""),
        ):
            agent.review(d)
        return d["_quality"], a["findings"]

    def test_grammar_scope(self):
        for title, accepted in [("修正英文资料", True), ("更新接口", False)]:
            q, fs = self.review(title, "README.md", "grammar", "P3", "low")
            self.assertEqual(bool(fs), accepted)
            self.assertEqual(bool(q["adjustments"]), accepted)

    def test_runtime_unchanged(self):
        for category, level in [("example_coverage", "P3"), ("correctness", "P2")]:
            q, fs = self.review("示例", "examples/demo.py", category, "P2", "medium")
            self.assertEqual(fs[0]["severity"], level)


class Delivery(TestCase):
    def test_target_change_and_recheck(self):
        import base64
        import review_memory
        from test_scheduler import Fake
        from twin import Twin
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from uuid import uuid4

        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        service = Twin(Path(tmp.name) / "test.sqlite", "bot", True)
        self.addCleanup(service.db.close)
        repo = Fake()
        repo.slug = "org/repo"
        repo.tip = TIP
        scan = repo.scan
        repo.scan = lambda *args: (
            (n, dict(row, _head=HEAD, _base=repo.tip)) for n, row in scan(*args)
        )

        def head(n):
            repo.snapshot = dict(
                merge_base=OLD,
                base=repo.tip,
                title="docs",
                body="Fix part of #658\nTrial merge with !1302 passed validation.",
                changed_files=1,
            )
            return HEAD

        repo.head = head
        repo.changes = lambda n: ([guide()], 0)
        repo.post_inline = Mock(return_value=dict(id=111))
        repo.post = Mock()

        def api(path, **params):
            if path == "/issues/658":
                return dict(body="验收材料")
            if path == "/pulls/1302":
                raise OSError()
            if path.startswith("/git/trees/"):
                return dict(
                    tree=[
                        dict(path=p, mode="100644")
                        for p in ("examples/README.md", "examples/guide.md")
                    ],
                    sha=HEAD,
                    truncated=False,
                )
            name = path[len("/contents/") :]
            text = ("单机8卡" if params["ref"] == TIP else "4卡或8卡").encode()
            return dict(
                type="file",
                encoding="base64",
                size=len(text),
                path=name,
                content=base64.b64encode(text).decode(),
            )

        repo.api = api
        seen = []

        def invoke(prompt, path, schema):
            if schema == "route.json":
                return dict(operators=[], topics=[], uncertain=False)
            if schema == "verify.json":
                return dict(
                    checks=[dict(id="R1-1", status="fixed", evidence="当前指南允许4卡")]
                )
            mem = review_memory.current.get()
            mem.sid = mem.sid or str(uuid4())
            pr = json.loads(prompt.splitlines()[-1])["pr"]
            seen.append(pr)
            if len(seen) == 1:
                f = finding(
                    path="examples/README.md",
                    code="| [部署](guide.md) | Atlas 350/850，4 或 8 卡 |",
                    severity="P2",
                    line=35,
                    root="guide-configuration",
                )
                a = result(f)
                a["ratings"][1].update(
                    value="2", refs=["N1"], evidence="卡数不符", details=["卡数不符"]
                )
                return a
            return dict(
                result(),
                followup=[dict(id="R1-1", status="fixed", evidence="当前指南允许4卡")],
            )

        with (
            patch.object(agent, "invoke", invoke),
            patch.object(agent, "skill", return_value=""),
        ):
            for cmd, tip in (("review", TIP), ("recheck", "d" * 40)):
                repo.tip = tip
                repo.requests.append((1110, cmd))
                service.poll(repo)
                service.drain(repo)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0]["context"]["contracts"][0]["text"], "单机8卡")
        current = seen[1]["context"]["contracts"][0]
        self.assertEqual(current["change"], "identical")
        self.assertEqual(current["text"], "4卡或8卡")
        self.assertEqual(current["ref"], HEAD)
        self.assertEqual(repo.post.call_count, 2)
        repo.post_inline.assert_called_once()
        self.assertIn("92/100", repo.post.call_args_list[0].args[1])
        self.assertIn("100/100", repo.post.call_args_list[1].args[1])
        self.assertIn("R1-1", repo.post.call_args_list[1].args[1])

    def test_large_issue_beside_full_diff(self):
        d = snapshot(
            *[dict(path=f"a{i}.md", diff="+" + "测" * 30000) for i in range(3)]
        )
        d["snapshot"]["body"] = "x" * 8405
        d["context"] = dict(
            related=[dict(number=658, required=True, body="测" * 15000)]
        )
        stats = dict(calls=0, max_model_calls=10, token_budget=350000)
        token = agent.usage.set(stats)
        self.addCleanup(agent.usage.reset, token)

        def invoke(prompt, path, schema):
            payload = json.loads(prompt.splitlines()[-1])
            if schema == "module.json":
                self.assertTrue(payload["related"][0]["deferred_to_main"])
                return module_reply()
            self.assertEqual(schema, "schema.json")
            self.assertEqual(
                payload["pr"]["context"]["related"][0]["body"], "测" * 15000
            )
            self.assertFalse(payload["pr"]["unread_files"])
            return result()

        with patch.object(agent, "invoke", invoke):
            self.assertIn("100/100", agent.review(d))

    def test_skipped_reason(self):
        text = agent.render(
            result(), True, dict(skipped=3, _skip_reasons=dict(budget=1, truncated=2))
        )
        self.assertIn("检视预算", text)
        self.assertIn("平台截断差异", text)
