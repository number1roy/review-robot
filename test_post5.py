"""Offline release regressions for material handling and in-flight delivery."""

import json
import re
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import agent
import claim_evidence as ce
import context
import inline
import planning
import review_context as rc
import twin
from options import options
from regression_fixtures import evidence
from test_context_repair import guide, snapshot, TIP
from test_scheduler import Fake
from test_v6 import HEAD, result
from verification.evidence import digest


class Dependencies(TestCase):
    def setUp(self):
        self.repo = Fake()
        self.repo.slug = "a/b"
        self.repo.api = Mock(side_effect=OSError())

    def test_unavailable_acceptance(self):
        for body in (
            "验收依据，详见 #658",
            "Fixes #569，#658",
            "验收依据 https://gitcode.com/a/b/issues/569，#658",
            "Fixes #569, see also #658",
            "验收依据，详见 https://gitcode.com/a/b/issues/658",
        ):
            with self.subTest(body=body):
                meta = dict(body=body)
                links = context.lookup(self.repo, meta, options())
                self.assertTrue(
                    next(r["required"] for r in links if r["number"] == 658)
                )
                d = dict(
                    command="review",
                    snapshot=meta,
                    context=dict(related=links),
                    files=[dict(path="a.md", diff="+x")],
                )
                with patch.object(agent, "invoke", return_value=result()):
                    self.assertIn("暂不评分", agent.review(d))

    def test_trial_is_separate(self):
        for text in (
            "Fixes #569 and trial merge with !1302",
            "Fixes #569，与 !1302 试合并验证通过",
            "Fixes #569。背景 !1302",
        ):
            self.assertEqual(
                context.dependencies(self.repo, dict(body=text)),
                [("issues", 569, True), ("pulls", 1302, False)],
            )
        self.assertEqual(
            context.dependencies(self.repo, dict(body="试合并 !3，验收依据，详见 !3")),
            [("pulls", 3, True)],
        )


class PendingDelivery(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "old.sqlite"
        self.repo = Fake()
        self.repo.slug = "a/b"
        self.repo.post = Mock()
        self.repo.post_inline = Mock(return_value=dict(id=22))
        self.repo.inline_comments = Mock(return_value=[])
        self.repo.api = Mock(return_value=dict(body="data"))
        self.body = "Fixes #658"

        def head(n):
            self.repo.snapshot = dict(base="base", title="sample", body=self.body)
            return "old"

        self.repo.head = head
        self.answer = "review\n<!-- review-twin:bot:42 -->"

    def seed(self, version="post2", plan=None, kind="issues", trial=False):
        fields = dict(
            title="sample",
            body=self.body,
            base_ref=None,
            head_ref=None,
            description_hash=None,
        )
        required = [
            dict(
                kind=kind,
                number=658,
                required=True,
                state=None,
                title="",
                body="data",
                digest=digest("data"),
            )
        ]
        if trial:
            required.append(dict(required[0], kind="pulls", number=1302))
        if version == "post4":
            required[0]["role"] = "direct"
            stamp = digest(["post4", fields, required, options()])
        else:
            stamp = digest([fields, required, options()])
        db = sqlite3.connect(self.file)
        with db:
            db.execute(
                "create table tasks(repo TEXT,cid TEXT,pr INTEGER,cmd TEXT,sha TEXT,base TEXT,answer TEXT,attempts INTEGER,status TEXT,author TEXT,materials TEXT,inline_json TEXT,task_id TEXT NOT NULL,primary key(repo,task_id),unique(repo,cid,cmd))"
            )
            db.execute(
                "insert into tasks values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    self.repo.key,
                    "42",
                    1,
                    "review",
                    "old",
                    "base",
                    self.answer,
                    1,
                    "pending",
                    "7",
                    stamp,
                    json.dumps(plan or []),
                    "42",
                ),
            )
        db.close()
        self.service = twin.Twin(
            self.file,
            "bot",
            True,
            Mock(side_effect=AssertionError("should replay saved answer")),
        )
        self.addCleanup(self.service.db.close)

    def drain(self):
        self.service.drain(self.repo)
        return self.service.db.execute("select status from tasks").fetchone()[0]

    def test_upgrade_retry(self):
        self.seed()
        self.assertEqual(self.drain(), "done")
        self.repo.post.assert_called_once_with(1, self.answer)
        self.service.run.assert_not_called()

    def test_legacy_github_pull(self):
        self.repo.github = True
        self.repo.api.return_value = dict(body="data", pull_request={"url": "link"})
        self.seed(kind="pulls")
        self.assertEqual(self.drain(), "done")

    def test_legacy_trial_merge(self):
        self.body = "Fixes #658，试合并 !1302"
        self.seed(trial=True)
        self.assertEqual(self.drain(), "done")

    def test_post4_partial(self):
        items = [
            dict(path="a.py", issue=f"R1-{i}", body="fix", line=i, state=state)
            for i, state in enumerate(["sent", "sending", "new"], 1)
        ]
        self.seed("post4", items)
        self.repo.inline_comments.return_value = [
            dict(id=2, body=inline.payload("bot", "42", items[1]))
        ]
        self.assertEqual(self.drain(), "done")
        self.repo.post_inline.assert_called_once()
        self.assertEqual(self.repo.post_inline.call_args.args[3], 3)
        self.repo.post.assert_called_once()

    def test_already_published(self):
        self.seed()
        self.repo.comments = lambda n: [dict(body=self.answer)]
        self.assertEqual(self.drain(), "done")
        self.repo.post.assert_not_called()

    def test_changed_legacy_material(self):
        self.seed()
        self.repo.api.return_value = dict(body="changed")
        self.assertEqual(self.drain(), "stale")
        self.repo.post.assert_not_called()

    def test_changed_description(self):
        self.seed("post4")
        self.body += " revised"
        self.assertEqual(self.drain(), "stale")
        self.repo.post.assert_not_called()

    def test_policy_changes_only_invalidate_new_review(self):
        service = twin.Twin(":memory:", "bot", True, Mock(return_value="reviewed"))
        self.addCleanup(service.db.close)
        self.repo.post.side_effect = [TimeoutError(), {}, {}]
        self.repo.requests = [(1, "review")]
        service.poll(self.repo)
        service.drain(self.repo)
        with service.db:
            service.db.execute("update tasks set ready=0")
        with patch.object(twin, "VERSION", "next"):
            service.drain(self.repo)
            self.assertEqual(
                service.db.execute("select status from tasks").fetchone()[0], "done"
            )
            self.assertEqual(service.run.call_count, 1)
            self.repo.requests.append((1, "review"))
            service.poll(self.repo)
            service.drain(self.repo)
            self.assertEqual(service.run.call_count, 2)


class RawEvidence(TestCase):
    def test_dense_csv_once(self):
        csv = "shape,round,status,ms\n" + "x,0,FAIL,123\n" * 8000
        body = csv + "\n" + "z" * 110000

        def invoke(prompt, path, schema):
            return evidence(json.loads(prompt.splitlines()[-1])["text"].strip()[:15])

        packet = dict(snapshot=dict(body=body))
        ce.prepare(packet, "", {}, options(), None, invoke, "auto")
        item = packet["snapshot"]
        self.assertEqual(item["reviewed_chars"], len(body))
        self.assertNotIn("body_truncated", item)
        self.assertEqual(item["csv_sources"], [dict(offset=0, text=csv)])
        for note in item["evidence_batches"]:
            for row in note["sources"]:
                self.assertGreaterEqual(row["offset"], len(csv))
                self.assertTrue(body.startswith(row["text"], row["offset"]))

    def test_partial_overlap_and_unicode(self):
        src = [dict(offset=1, text="甲乙丙丁戊己"), dict(offset=8, text="庚辛壬")]
        saved = [dict(offset=2, text="乙丙"), dict(offset=5, text="戊己 庚")]
        self.assertEqual(
            ce.uncovered_sources(src, saved),
            [
                dict(offset=1, text="甲"),
                dict(offset=4, text="丁"),
                dict(offset=9, text="辛壬"),
            ],
        )

    def test_duplicate_text_at_different_offset(self):
        self.assertEqual(
            ce.uncovered_sources(
                [dict(offset=9, text="FAIL")], [dict(offset=2, text="FAIL")]
            ),
            [dict(offset=9, text="FAIL")],
        )


class EffectiveSource(TestCase):
    def test_unchanged_forwarder(self):
        def load(path, ref):
            if path == "examples/guide.md":
                return "[部署](limits.md)"
            return "8 卡" if ref == TIP else "4 卡"

        rows = rc.contracts(snapshot(guide()), {}, load, 3000)
        self.assertEqual([r.get("text") for r in rows], ["8 卡"])
        self.assertEqual(rows[0]["path"], "examples/limits.md")
        self.assertEqual(rows[0]["anchors"][0]["line"], 35)

    def test_forwarder_limits(self):
        for text in (
            "[a](a.md) [b](b.md)",
            "[self](guide.md)",
            "[a](https://site.org/guide.md)",
        ):
            read = Mock(return_value=text)
            self.assertEqual(rc.contracts(snapshot(guide()), {}, read, 3000), [])
            self.assertEqual(read.call_count, 3)

    def resolve(self, source):
        d = snapshot(dict(path="example.py", diff="+from lib import run\n+run()"))
        lib = {
            "lib/__init__.py": source,
            "lib/actual.py": "def run(): return 1",
            "lib/slow.py": "def run(): return 2",
        }
        return rc.contracts(
            d, dict.fromkeys(lib, "100644"), lambda p, r: lib.get(p), 4000
        )

    def test_module_scope_only(self):
        rows = self.resolve(
            "class Helper:\n    def run(self): pass\nfrom .actual import run"
        )
        self.assertEqual([row["path"] for row in rows], ["lib/actual.py"])
        self.assertFalse(self.resolve("def outer():\n    def run(): pass"))
        self.assertFalse(self.resolve("'''\ndef run(): pass\n'''"))

    def test_conditional_and_rebound(self):
        for src in (
            "if flag:\n    from .actual import run\nelse:\n    from .slow import run",
            "if flag:\n    from .actual import run",
            "def run(): pass\nrun = wrapper(run)",
            "from .actual import run\nfrom .slow import run",
            "from .actual import run\nfrom .slow import *",
            "def run(",
        ):
            with self.subTest(src=src):
                self.assertFalse(self.resolve(src))

    def test_complete_line_only(self):
        text = "def f():\n    # " + "x" * 2270 + "\n    return 1234567890123456789\n"
        row = rc.window("impl.py", "head", text, re.compile("def f"), 2300)
        self.assertNotIn("return 123", row["text"])
        row.update(ref=HEAD)
        check = dict(
            path="impl.py",
            line=3,
            code="return 123",
            status="resolved",
            reason="verified",
            conclusion="confirmed",
        )
        for key in ("contracts", "fragments", "supplement"):
            packet = dict(files=[], head=HEAD, context={})
            (packet if key == "supplement" else packet["context"])[key] = [row]
            self.assertFalse(planning.valid_resolution(check, packet))
            row.update(text=text[:2300], last_complete=False)
            self.assertFalse(planning.valid_resolution(check, packet))
            row.update(text=text, last_complete=True)
            self.assertTrue(
                planning.valid_resolution(
                    dict(check, code="return 1234567890123456789"), packet
                )
            )

    def test_line_limits(self):
        for raw, n, expected in [
            ("ab\r\ncd", 3, ""),
            ("ab\r\ncd", 4, "ab\r\n"),
            ("ab\ncd", 5, "ab\ncd"),
            ("ab\ncd", 4, "ab\n"),
            ("x" * 8000, 6000, ""),
        ]:
            self.assertEqual(rc.complete_lines(raw, n), expected)

    def test_supplement_skips_oversize_line(self):
        d = snapshot(dict(path="example.py", diff="+x"))
        r = Fake()
        r.api = Mock()
        with (
            patch.object(
                context,
                "tree",
                return_value=({"example.py": "100644", "lib/core.py": "100644"}, True),
            ),
            patch.object(context, "read", return_value="x" * 8000),
        ):
            context.collect(r, d, options(), {}, [])
            self.assertEqual(d["_supplement"]("lib/core.py"), [])
