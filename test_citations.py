from unittest import TestCase
import citations
import planning
import quality_gate

HEAD = "a" * 40


def packet(text, start=1, **kw):
    row = dict(path="route.py", text=text, ref=HEAD, side="head", start=start, **kw)
    p = dict(head=HEAD, files=[], supplement=[row])
    citations.label(p)
    return p


class Evidence(TestCase):
    def test_pinned_delivery(self):
        p = packet("return serve(value)\n", 42)
        row = dict(path="route.py", quote="return serve(value)", evidence_id=p["supplement"][0]["evidence_id"])
        self.assertEqual(citations.Index(p).resolve(row)["line"], 42)
        for changed in (dict(p, head="b"*40), dict(p, supplement=[]),
                        packet("return serve(value)\n", 41), packet("return serve(value)",42,fragment=True)):
            self.assertFalse(citations.Index(changed).resolve(row)["line"])
        self.assertFalse(citations.Index(p).resolve(dict(row,quote="return serve(other)"))["line"])

    def test_main_gap(self):
        p = packet("result = run(data)", 30)
        p["modules"] = [dict(gap_id="G1",gap="run")]
        answer = dict(gap_checks=[dict(id="G1",path="route.py",quote="result = run(data)",
                                       status="resolved",reason="result",conclusion="valid")])
        citations.resolve_main(p,answer)
        self.assertEqual(planning.gap_review(p,answer)[1]["G1"]["proposal"]["line"],30)
