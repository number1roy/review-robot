from unittest import TestCase
from unittest.mock import Mock, patch
import context
import planning
import source_budget as sb
from options import options
from regression_fixtures import module_reply
from test_v6 import HEAD


class Large(TestCase):
    def test_verified_rename(self):
        for old in ("original", "different"):
            d = dict(files=[dict(path="new.h", previous_path="old.h", diff="The file is empty")],
                     head=HEAD, snapshot=dict(merge_base="b"*40))
            with patch.object(context, "tree", return_value=({"new.h":"100644"}, True)), \
                 patch.object(context, "read", side_effect=["original", old, OSError()]):
                ctx = context.collect(Mock(github=False), d, options(), {}, [])
            self.assertEqual("new.h" in d["_critical"], old != "original")
            self.assertEqual(bool(ctx.get("verified_moves")), old == "original")

    def test_creation_must_reach_model(self):
        f = dict(path="test.py", created=True, diff="@@ -0,0 +1 @@\n+assert True")
        data = dict(files=[f], _critical=[], _source_budget={"reads":0})
        for packet, expected in [(dict(files=[f]), 1), (dict(module_only=["test.py"]), 1), ({}, 0)]:
            self.assertEqual(sb.audit(data, packet, set())["changed_full"], expected)
        self.assertFalse(sb.creation(dict(f, diff="@@ -0,0 +1,2 @@\n+x")))

    def test_schema(self):
        code = 'm.def("foo() -> Tensor");'
        diff = "@@ -1 +1 @@\n-old\n+" + code
        self.assertTrue(sb.schema_sections("register.cpp", code, diff))
        self.assertFalse(sb.schema_sections("register.cpp", code + "extra", diff))

    def test_partial_savings(self):
        f = {"b.h":dict(diff=""), "a.py":dict(diff="@@ -1 +1 @@\n-x=0\n+x=1")}
        plans = sb.plan(f, {"a.py":"x=1\n" + "#"*500, "b.h":"x"*10000}, 300)
        self.assertIn("a.py", plans)

    def test_module_preserves_smaller(self):
        files=[dict(path=p, diff="+ok") for p in ("a.py","b.py")]
        packet=dict(files=files,context=dict(head={"a.py":"x"*30000,"b.py":"y=1"}))
        paths=set()
        planning.summarize(packet,[files],[],"",".",Mock(return_value=module_reply()),
                           limit=4000, delivered=paths)
        self.assertEqual(paths, {"b.py"})
