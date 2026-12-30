from unittest import TestCase
from test_v6 import finding
import inline


class Anchors(TestCase):
    def test_resume(self):
        lines = {33:'sources=hash_scripts(),', 37:'opp=getenv("OPP"),'}
        index = {"runner.py":lines}
        for path, line, role, target in [
            ("runner.py",37,"condition",37), ("runner.py",37,"overall",0),
            ("other.py",37,"omission",0), ("runner.py",35,"cause",0)]:
            f = finding(path="runner.py",line=33,code=lines[33])
            decision = dict(anchor_role=role, anchor_line=line, anchor_reason="identifies build by path",
                            citations=[dict(path=path,line=line,code=lines[37])])
            inline.semantic_anchor(index, f, decision)
            self.assertEqual(f["line"], target)
            self.assertEqual(inline.anchor(index, f), target or None)
