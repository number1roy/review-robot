from regression_fixtures import module_reply
from unittest import TestCase
from unittest.mock import patch
import agent, context, planning, review_memory
from options import options
from test_v6 import HEAD, result, finding
from test_inline import DIFF


class Planning(TestCase):
    def test_manifest(self):
        rows = [
            dict(filename="kernel.cpp", patch="+123"),
            dict(filename="docs.md", patch="+123"),
            dict(filename="a", truncated=True, patch="+x"),
            dict(filename="x", patch="+a"),
        ]
        files, manifest = planning.select(rows, 6, 4, 2)
        self.assertEqual(
            [r["reason"] for r in manifest], ["", "", "truncated", "budget", "unlisted"]
        )
        self.assertEqual(manifest[-1]["count"], 2)
        self.assertEqual(len(planning.groups(files, 4, 2)), 2)
        self.assertEqual(planning.coverage(dict(files=[]), {}, False), "D")
        self.assertEqual(
            planning.coverage(dict(files=files, skipped=1), result(), False), "C"
        )

    def test_gap(self):
        data = dict(
            head=HEAD,
            snapshot=dict(merge_base="b" * 40),
            files=[dict(path="foo.py", diff="+x")],
        )
        index = {
            k: "100644"
            for k in ("foo.py", "caller.py", "mod/foo.h", "aux.py", ".env.py")
        }
        with (
            patch.object(context, "tree", return_value=(index, True)),
            patch.object(context, "read", return_value="pass") as read,
        ):
            ctx = context.collect(self, data, options(), {}, [])
            self.assertIn("caller.py", ctx["head"])
            self.assertIn("mod/foo.h", ctx["head"])
            extra = data["_supplement"]("aux.py .env.py")
            self.assertEqual([s["side"] for s in extra], ["head", "before"])
            self.assertEqual(read.call_args.args[2], "b" * 40)
            self.assertEqual({s["path"] for s in extra}, {"aux.py"})

    def api(self, *args):
        raise AssertionError()

    def test_synthesis(self):
        data = dict(
            files=[
                dict(path="kernel.py", diff=DIFF),
                dict(path="caller.py", diff=DIFF),
            ],
            head=HEAD,
        )
        m = review_memory.Memory(None, {}, opts=dict(options(), module_chars=len(DIFF)))
        token = review_memory.current.set(m)
        self.addCleanup(review_memory.current.reset, token)

        def invoke(prompt, path, schema):
            if schema == "module.json":
                return module_reply(findings=[finding()], contracts="foo")
            if schema == "verify.json":
                return dict(checks=[])
            self.assertIn("contracts", prompt)
            return result()

        with (
            patch.object(agent, "invoke", invoke),
            patch.object(agent, "skill", return_value=""),
        ):
            self.assertIn("暂不评分", agent.review(data))
        self.assertEqual(data["_quality"]["modules"], 2)
        self.assertEqual(data["_quality"]["coverage"], "C")
        self.assertFalse(m.inline_plan)
