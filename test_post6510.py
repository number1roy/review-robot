from unittest import TestCase
from unittest.mock import Mock
from pathlib import Path
from review_memory import Memory
from quality_gate import reconcile_history
from test_v6 import result, HEAD


class History(TestCase):
    def status(self, state, present, original="b"*40):
        before = dict(origins={"R1-1":["1",original]})
        data = dict(head=HEAD, _original_line=Mock(return_value=present), files=[])
        packet = dict(files=[],context=dict(head={"lib.cpp":"compensate();"}))
        check = dict(status=state, chain="direct", citations=[
            dict(path="lib.cpp", line=1, code="compensate();")])
        return reconcile_history("R1-1", check, before, data, packet)["status"]

    def test_original_compensation(self):
        self.assertEqual(self.status("fixed", True), "unknown")
        self.assertEqual(self.status("fixed", False, HEAD), "unknown")
        self.assertEqual(self.status("false_positive", True), "false_positive")
        self.assertEqual(self.status("fixed", None), "unknown")
        self.assertEqual(self.status("fixed", False), "fixed")

    def test_new_test_match(self):
        from quality_gate import related_tests
        tests = [dict(path="tests/new.py", diff="+def test_reverse():", created=True),
                 dict(path="tests/helpers.py", diff="+q.flip(1)")]
        self.assertEqual(related_tests("reverse flip", None, tests), ["tests/helpers.py","tests/new.py"])

    def test_partial(self):
        m = Memory(Path("."), {"open":{"R1-1":"P2 issue"}})
        a = dict(result(), followup=[dict(id="R1-1", status="partially_fixed", evidence="only Pack")])
        text = m.record({"head":HEAD}, a, None, [], True)
        self.assertIn("部分修复", text)
        self.assertIn("R1-1", m.result["open"])
