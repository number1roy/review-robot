"""Score contracts across validation, reconciliation and report rendering."""

from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

import adjudication
import agent
import claim_evidence
import context
import quality_gate
import review_memory
import reports
from test_inline import DIFF
from test_post6 import material, review
from test_v6 import finding
from test_v621 import check


class Contracts(TestCase):
    def reconcile(self, answer, data, response):
        audit = adjudication.inspect(answer, data, data, "p", "r", {}, None)
        invoke = Mock(return_value=response)
        claim_evidence.check(answer, data, invoke, "auto", {}, audit, data)
        adjudication.deduplicate(answer["ratings"], audit)
        return answer["ratings"][3]["value"], invoke.call_count

    def proof(self, body, citation, **kwargs):
        data = material()
        data["snapshot"]["body"] = body
        answer = review("3", status="supported", gap="", **kwargs)
        item = dict(
            id="C1", version="current", source="PR", quote=citation, applicability=""
        )
        return self.reconcile(
            answer, data, dict(status="supported", reason="充分", proofs=[item])
        )

    def test_history(self):
        body = "旧版加速2倍。本版性能尚未验证。"
        for citation in ("C1", "加速2倍", "旧版加速2倍", "2倍"):
            with self.subTest(citation=citation):
                self.assertEqual(
                    self.proof(body, citation, version="historical", quote="加速2倍"),
                    ("unknown", 1),
                )

    def test_overlapping_relation(self):
        data = material()
        text = "旧版本加速2倍，本版性能尚未验证。"
        data["snapshot"]["body"] = text
        for relation in ("V1", text, "旧版本加速2倍，"):
            with self.subTest(relation=relation):
                answer = review(
                    "3",
                    version="historical",
                    quote="加速2倍",
                    status="supported",
                    gap="",
                )
                proof = dict(
                    id="C1",
                    source="PR",
                    quote="C1",
                    version="historical",
                    applicability=relation,
                )
                self.assertEqual(
                    self.reconcile(
                        answer,
                        data,
                        dict(status="supported", reason="已核实", proofs=[proof]),
                    ),
                    ("unknown", 1),
                )

    def test_new_measurement(self):
        self.assertEqual(
            self.proof("旧版6/6。本次实测8/8。", "本次实测8/8", version="historical"),
            ("3", 1),
        )

    def test_misbound(self):
        for citation in ("C1", "C2", "V1", " C2 ", "c2"):
            with self.subTest(citation=citation):
                self.assertEqual(
                    self.proof(
                        "设备 " + citation + "，无测速记录",
                        citation,
                        source="issues/999",
                    ),
                    ("unknown", 1),
                )

    def test_missing_claims(self):
        for value in ("0", "1", "2", "3", "NA", "unknown"):
            for outside in (False, True):
                answer = review(value, in_scope=False)
                if not outside:
                    answer["claims"] = []
                expected = (value, 0) if value in ("NA", "unknown") else ("NA", 1)
                with self.subTest(value=value, outside=outside):
                    self.assertEqual(
                        self.reconcile(
                            answer,
                            material(),
                            dict(status="inapplicable", reason="无适用主张"),
                        ),
                        expected,
                    )

    def test_unsubstantiated_full_marks(self):
        answer = dict(review("3"), claims=[])
        self.assertEqual(
            self.reconcile(
                answer, material(), dict(status="supported", reason="已支持")
            ),
            ("unknown", 1),
        )

    def test_malformed_quote(self):
        self.assertEqual(
            self.proof("设备 C2", None, source="issues/999"), ("unknown", 1)
        )

    def test_legacy(self):
        answer = review("3")
        del answer["claims"]
        self.assertEqual(self.reconcile(answer, material(), {}), ("3", 0))

    def test_duplicate(self):
        for coverage, claim in (([], []), (["N1"], ["N1"]), (["N1"], []), ([], ["N1"])):
            data = material()
            data.update(files=[dict(path="kernel.py", diff=DIFF)], skipped=0)
            answer = review("0", status="absent", quote="没有验证")
            data["snapshot"]["body"] = "没有验证"
            answer["findings"] = [finding(severity="P2")]
            reason = "没有任何测试记录"
            for row, refs in zip(answer["ratings"][2:4], (coverage, claim)):
                row.update(value="0", refs=refs, details=[reason], evidence=reason)
            replies = {
                "schema.json": answer,
                "route.json": dict(operators=[], topics=[], uncertain=False),
                "verify.json": dict(checks=[check("N1", "open")]),
                "claim.json": dict(status="absent", reason=reason),
            }
            memory = review_memory.Memory(Path("."), {}, ephemeral=True)
            token = review_memory.current.set(memory)
            try:
                with patch.object(agent, "invoke", lambda p, path, s: replies[s]):
                    text = agent.review(data)
            finally:
                review_memory.current.reset(token)
            self.assertEqual(memory.audit["points"], 70)
            self.assertEqual(text.count(reason), 1)
            self.assertEqual(
                memory.audit["rows"][3]["refs"], ["T1-1"] if coverage or claim else []
            )

            db = Mock()
            db.execute.return_value = MagicMock()
            db.execute.return_value.fetchone.return_value = None
            score = reports.score(db, "gitcode:a/b", 1, memory.audit, "fp")
            self.assertIn("70/100", score)
            self.assertEqual(score.count(reason), 1)
            self.assertEqual(score.count("本次评分依据"), int(bool(coverage or claim)))

    def test_mixed_shared_deductions(self):
        for refs, reason in [(["N1", "N2"], "没有记录"), (["N1"], "测试数据缺失")]:
            answer = review("0", status="absent")
            for row in answer["ratings"][2:4]:
                row.update(
                    value="0", refs=["N1"], evidence="没有记录", details=["没有记录"]
                )
            answer["ratings"][2]["refs"] = refs
            quality_gate.grade(answer, {"N1": "N1", "N2": "N2"}, {}, set())
            self.reconcile(answer, material(), dict(status="absent", reason=reason))
            self.assertEqual(answer["ratings"][2]["value"], "unknown")
            self.assertEqual(answer["ratings"][3]["value"], "0")

    def test_independent_refs(self):
        answer = review("2")
        answer["ratings"][2].update(
            value="2", refs=["N1"], evidence="缺单测", details=["缺单测"]
        )
        answer["ratings"][3].update(refs=["N1", "N2"])
        quality_gate.grade(answer, {"N1": "N1", "N2": "N2"}, {}, set())
        self.reconcile(answer, material(), dict(status="bounded", reason="缺性能对照"))
        self.assertIn("N2", answer["ratings"][3]["refs"])
        self.assertEqual(answer["ratings"][2]["value"], "2")

    def test_dependency(self):
        repo = Mock(github=False, slug="a/b")
        repo.api.side_effect = OSError()
        for body, required in [
            ("Independent verification: #658", True),
            ("Required validation results: #658 (independent verification)", True),
            ("Can merge independently with !658", False),
            ("Validation in a trial merge with !658", False),
        ]:
            with self.subTest(body=body):
                data = material()
                data["context"]["related"] = context.lookup(
                    repo,
                    dict(body=body),
                    dict(fetch_related_issues=True, max_related_issues=5),
                )
                self.assertEqual(
                    self.reconcile(review("3", status="supported", gap=""), data, {}),
                    ("unknown" if required else "3", 0),
                )
