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

    def test_1302_parameter(self):
        p = packet("def route(txt_len):\n    return dispatch(\n        model=model,\n"
                   "        enabled=True,\n        mode=mode,\n        text_length=txt_len,\n    )\n",243)
        p["file_scope"] = dict(docs_only=True)
        old = dict(path="route.py", line=245,code="text_length=txt_len,")
        check = dict(id="G1",status="resolved",evidence="传递长度",citations=[old])
        citations.resolve_checks(p,[check])
        self.assertEqual(check["citations"][0]["line"],248)
        self.assertTrue(quality_gate.verified_gap(dict(require_citation=True,proposal=old),check,p))
        self.assertEqual(citations.Index(p).resolve(dict(path="route.py",quote=old["code"]))["line"],248)

    def test_disambiguation(self):
        p = packet("def first():\n    send(\n        size=n,\n    )\n"
                   "def second():\n    queue(\n        size=n,\n    )\n")
        idx = citations.Index(p)
        def locate(**kw):
            return idx.resolve(dict(path="route.py",quote="size=n,",**kw))["line"]
        self.assertEqual(locate(),0)
        self.assertEqual(locate(callee="send"),3)
        self.assertEqual(locate(symbol="second"),7)
        self.assertEqual(locate(before="queue("),7)
        self.assertEqual(locate(before="send(",callee="queue"),0)
        self.assertFalse(idx.resolve(dict(path="route.py",quote=")"))["line"])

    def test_generic_requires_context(self):
        idx = citations.Index(packet("if size < 0:\n    return 0"))
        r = dict(path="route.py",quote="return 0")
        self.assertFalse(idx.resolve(r)["line"])
        self.assertFalse(idx.resolve(dict(r,before="if size <= 0:"))["line"])
        self.assertEqual(idx.resolve(dict(r,before="if size < 0:"))["line"],2)

    def test_anchor_only_cited_addition(self):
        p = packet("send(value)")
        p["files"] = [dict(path="main.py",diff="@@ -0,0 +5 @@\n+read(value)")]
        v = dict(id="N1",anchor_quote="send(value)",citations=[dict(path="route.py",quote="send(value)")])
        citations.resolve_checks(p,[v])
        self.assertFalse(v["anchor_line"])
        v["anchor_quote"]="read(value)"
        v["citations"].append(dict(path="main.py",quote="read(value)"))
        citations.resolve_checks(p,[v])
        self.assertEqual(v["anchor_line"],5)


class Claims(TestCase):
    def setUp(self):
        self.p = packet("first = open_file()\nsecond = read_file()")
        self.item = dict(proposal=dict(status="resolved",claims=["open","read"],path="route.py"))
        self.check = dict(status="resolved",evidence="valid",citations=[
            dict(path="route.py",code="first = open_file()",line=1,supports=[1],role="required"),
            dict(path="route.py",code="second = read_file()",line=2,supports=[2],role="required")])

    def test_role_and_coverage(self):
        def ok():
            return quality_gate.verified_gap(self.item,self.check,self.p)
        self.assertTrue(ok())
        rows = self.check["citations"]
        rows.append(dict(rows[1],role="supporting",line=99))
        self.assertTrue(ok())
        for role in ("conflict","required","counterexample"):
            rows[2]["role"]=role
            self.assertFalse(ok())
        rows[2].update(line=2,role="conflict")
        self.assertFalse(ok())
        rows.pop()
        rows[1]["role"]="supporting"
        self.assertFalse(ok())
        rows[1].update(role="required",supports=[1])
        self.assertFalse(ok())

    def test_repair(self):
        from options import options
        from unittest.mock import Mock
        p = packet("if one:\n    send(value)\nelse:\n    send(value)")
        for mode in ("ok","disabled","timeout","budget","oversize","bad","duplicate"):
            c = citations.Index(p).resolve(dict(path="route.py",quote="send(value)",role="required"))
            self.assertEqual(c["citation_error"],"CITATION_AMBIGUOUS")
            choices = [dict(id="G1/0",choice=2 if mode!="bad" else 3)]
            mock = Mock(return_value=dict(choices=choices*(2 if mode=="duplicate" else 1)))
            opts = options()
            if mode=="disabled":opts["citation_repair"]=False
            if mode=="oversize":opts["citation_repair_input_limit"]=10
            if mode=="timeout":mock.side_effect=TimeoutError()
            stats = dict(calls=9 if mode=="budget" else 1)
            errors = citations.repair({"G1":dict(status="resolved",citations=[c])},
                {"G1":dict(proposal=dict(conclusion="first branch"))},p,mock,None,stats,opts)
            self.assertEqual(c["line"],2 if mode=="ok" else 0)
            self.assertEqual(mock.call_count,int(mode not in ("disabled","budget","oversize")))
            if mode=="timeout":self.assertEqual(errors["G1"],"VERIFICATION_TIMEOUT")
            if mode=="budget":self.assertEqual(errors["G1"],"VERIFICATION_BUDGET")
