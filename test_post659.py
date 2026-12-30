from unittest import TestCase
from quality_gate import challenge_result
from test_v6 import finding


class Chain(TestCase):
    def test_upstream(self):
        f = finding()
        packet = dict(files=[], context=dict(head={"kernel.py":"bad()", "plugin.cpp":"guard();"}))
        check = dict(status="open", chain="cross_file", counterexample="guard covers only empty input",
                     citations=[dict(path="kernel.py", line=1, code="bad()")])
        self.assertEqual(challenge_result(f, check, packet)["status"], "unknown")
        check["citations"].append(dict(path="plugin.cpp", line=1, code="guard();"))
        self.assertEqual(challenge_result(f, check, packet)["status"], "open")
        check["citations"][1]["line"] = 9
        self.assertEqual(challenge_result(f, check, packet)["status"], "unknown")
        check["citations"][1]["line"] = 1
        check.update(status="false_positive", chain="refuted")
        self.assertEqual(challenge_result(f, check, packet)["status"], "false_positive")

    def test_workspace_advice(self):
        f = finding()
        packet = dict(files=[], context=dict(head={"kernel.py":"allocate()"}))
        check = dict(status="open", chain="advice", counterexample="only theoretical overhead",
                     citations=[dict(path="kernel.py", line=1, code="allocate()")])
        challenge_result(f, check, packet)
        self.assertEqual((f["severity"], f["category"]), ("P3", "suggestion"))
