from unittest import TestCase
from unittest.mock import Mock
import claim_evidence
from quality_gate import allocate
from test_v6 import result


class Allocation(TestCase):
    def test_gap(self):
        rows = result()["ratings"]
        rows[1].update(value="2", refs=["N1"], evidence="stale build", details=["resume"])
        allocate(rows, {"N1":"test_gap"})
        self.assertEqual([r["value"] for r in rows], ["3","3","2","3","3"])
        self.assertEqual(rows[2]["refs"], ["N1"])
        allocate(rows, {"N1":"suggestion"})
        self.assertEqual(rows[2]["value"], "3")

    def test_1247_no_device_results(self):
        for packet, reason, expected in [
            ({"skipped":1}, "无设备输出","unknown"),
            ({}, "附件不可访问", "unknown"),
            ({}, "仅测试设计，设备验证待执行，已核对其余材料无实际输出","0")]:
            a = result()
            a["ratings"][3]["value"] = "unknown"
            a["claims"] = [dict(in_scope=True,status="absent")]
            invoke = Mock(return_value=dict(status="absent",reason=reason))
            claim_evidence.check(a, dict(packet,files=[]), invoke, "", None)
            self.assertEqual(a["ratings"][3]["value"], expected)
