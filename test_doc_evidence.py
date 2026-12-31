"""Document evidence regressions with unrelated names, paths and input shapes."""
from unittest import TestCase
from unittest.mock import Mock, patch

import agent
import context
import planning
import quality_gate
import review_context as rc
from options import options
from test_context_repair import HEAD, OLD, TIP, guide, snapshot
from test_v6 import result


class DocumentEvidence(TestCase):
    def test_same_content_guides_are_still_evidence(self):
        data = snapshot(*(guide("index.md", f"site{i}.md") for i in range(3)))
        rows = rc.contracts(data, {}, lambda p, ref: "Atlas 700, 2 GPUs", 500)
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["ref"] == HEAD and r["change"] == "identical" for r in rows))

    def test_pinned_forwarding_not_external_urls(self):
        prefix = "https://gitcode.com/acme/reports/blob/"
        data = snapshot(guide(link=prefix+"stable/install.md"),
                        guide(link="https://other.test/acme/reports/blob/stable/secret.md"))
        data.update(repository="gitcode:acme/reports")
        data["snapshot"]["base_ref"] = "stable"
        load = Mock(side_effect=["8 GPUs [Older]("+prefix+OLD+"/install.md)", "4 GPUs"])
        rows = rc.contracts(data, {}, load, 500)
        self.assertEqual([(r["side"], r["ref"]) for r in rows], [("target",TIP),("archive",OLD)])
        self.assertEqual([a.args for a in load.call_args_list],[("install.md",TIP),("install.md",OLD)])

    def test_prior_import_full_methods_and_shared_limit(self):
        doc = "from lib.reader import Reader as Local\n"
        method = "    def refresh(self):\n" + "        # filler\n"*160 + "        return State()\n"
        files = {"manual.md":doc, "lib/reader.py":"class Reader:\n"+method}
        files.update({f"notes{i}.md":"text"*8000 for i in range(20)})
        data = snapshot(dict(path="manual.md",diff="@@ -8,0 +9,2 @@\n+obj = Local()\n+obj.refresh()"),
                        *(dict(path=p,diff="+text") for p in files if p.startswith("notes")))
        with patch.object(context,"audit_changes",return_value={}), patch.object(
                context,"tree",return_value=(dict.fromkeys(files,"100644"),True)), patch.object(
                context,"read",side_effect=lambda repo,p,ref,size: files[p]) as read:
            ctx = context.collect(Mock(github=False),data,options(),{},[])
            self.assertEqual(ctx["contracts"][0]["text"],method)
            self.assertLessEqual(read.call_count, options()["max_context_files"])
            self.assertEqual(data["_source_budget"]["reads"],read.call_count)
            self.assertLessEqual(data["_source_budget"]["initial_chars"],options()["max_extra_context_chars"])

    def test_named_definition_imports_and_unrelated_method(self):
        files = {"pkg/store.py":"from .helpers import to_id\nfrom .modes import Mode\ndef lookup(key):\n    return to_id(key)",
                 "pkg/helpers.py":"def to_id(key): return str(key)",
                 "pkg/modes.py":"class Wrong:\n    def __init__(self): pass\nclass Mode:\n    def __init__(self): self.ready=True"}
        def resolve(limit):
            return rc.gap_definitions(dict.fromkeys(files, "100644"), "pkg/store.py lookup Mode.__init__",
                                      HEAD,lambda p,h: files[p],["pkg/store.py"],limit)
        rows = resolve(1000)
        self.assertEqual({r["symbol"] for r in rows},{"lookup","Mode","to_id"})
        self.assertFalse(any("Wrong" in r["text"] for r in rows))
        self.assertFalse(resolve(10))

    def test_no_incomplete_or_invalid_definition(self):
        self.assertFalse(rc.sections("a.py","def parse(data):\n    return data","parse",23))
        self.assertFalse(rc.sections("a.py","def parse(","parse",300))
        self.assertFalse(rc.gap_definitions({"a.py":"120000"},"parse",HEAD,self.fail,["a.py"],300))

    def test_markdown_section_boundaries(self):
        text = "# Intro\nhello\n## Streaming\nfirst\nlast\n## Other\nwrong"
        row, = rc.sections("guide.md",text,"Streaming",40)
        self.assertEqual((row["start"],row["text"]),(3,"## Streaming\nfirst\nlast\n"))
        self.assertFalse(rc.sections("guide.md",text,"Streaming",15))

    def test_plain_docs_skip_operator_route_but_mixed_and_renamed_still_route(self):
        for suffix, source, routed in [("md","",False),("md","code.py",True),("py","",True)]:
            data = snapshot(dict(path="a."+suffix,diff="+x",previous_path=source))
            with patch.object(agent,"route",return_value=([],[],False)) as route, patch.object(
                    agent,"skill",return_value=""), patch.object(agent,"invoke",return_value=result()):
                agent.review(data)
            self.assertEqual(route.called,routed)

    def test_leave_budget_for_review_and_claim(self):
        data = snapshot(guide())
        data["_supplement"] = Mock(return_value=[])
        stats = dict(calls=0,token_budget=350000,max_model_calls=10,input_tokens=250000)
        token = agent.usage.set(stats)
        self.addCleanup(agent.usage.reset,token)
        with patch.object(agent,"skill",return_value=""), patch.object(
                agent,"invoke",return_value=dict(result(),partial=True,gap="other.py")):
            agent.review(data)
        data["_supplement"].assert_not_called()

    def test_large_routing_function_and_imported_consumer(self):
        files = {
            "pkg/route.py": "from .handlers import route_bytes_v2\ndef route_bytes(mode):\n"
            + "    if mode == 1:\n" + "        x = 123\n"*900
            + "    elif mode == 2:\n        return route_bytes_v2(mode)\n    return 0\n",
            "pkg/handlers.py": "def route_bytes_v2(mode):\n    return mode + 1\n",
        }
        rows = rc.gap_definitions(dict.fromkeys(files,"100644"),"pkg/route.py route_bytes",
                                  HEAD,lambda p,h:files[p],["pkg/route.py"],2000)
        self.assertIn("route_bytes_v2", {r["symbol"] for r in rows})
        part = next(r for r in rows if r.get("scope")=="statements" and "elif" in r["text"])
        self.assertIn("return route_bytes_v2(mode)",part["text"])
        self.assertEqual(part["start"],904)
        self.assertLessEqual(sum(len(r["text"]) for r in rows),2000)

    def test_document_gap_uses_shared_budget_and_skips_unrelated_files(self):
        files = {"readme.md":"# intro", "store/cache_loader.py":"def cache_loader(x): return x",
                 "a.py":"def other(): pass"}
        data = snapshot(dict(path="readme.md",diff="+description"))
        with patch.object(context,"audit_changes",return_value={}), patch.object(
                context,"tree",return_value=(dict.fromkeys(files,"100644"),True)), patch.object(
                context,"read",side_effect=lambda repo,p,ref,size: files[p]):
            context.collect(Mock(github=False),data,options(),{},[])
            rows = data["_document_gaps"]("cache_loader")
        self.assertEqual([r["path"] for r in rows],["store/cache_loader.py"])
        self.assertEqual(data["_source_budget"]["gap_chars"],len(files[rows[0]["path"]]))

    def test_ambiguous_conclusion_needs_independent_source(self):
        packet = dict(files=[],head=HEAD,file_scope=dict(docs_only=True),
                      modules=[dict(gap_id="G1",gap="check return")],
                      supplement=[dict(path="x.py",side="head",ref=HEAD,start=30,text="return item")])
        cite = dict(path="x.py",line=30,code="return item")
        proposal = dict(cite,id="G1",status="resolved",reason="返回单个对象",conclusion="未确认契约冲突")
        def evaluate():
            return planning.gap_review(packet,dict(gap_checks=[proposal]))
        pending, candidates = evaluate()
        self.assertFalse(pending)
        self.assertTrue(candidates["G1"]["require_citation"])
        verdict = dict(status="resolved",citations=[cite],evidence="检查到直接返回对象")
        def approved(**kw):
            return quality_gate.verified_gap(candidates["G1"],dict(verdict,**kw),packet)
        self.assertTrue(approved())
        self.assertFalse(approved(status="unknown"))
        self.assertFalse(approved(citations=[]))
        self.assertFalse(approved(citations=[dict(cite,line=31)]))
        self.assertFalse(approved(evidence="无法确认"))
        packet["supplement"][0]["ref"] = OLD
        self.assertFalse(approved())
        self.assertEqual(evaluate()[0],["check return"])
        packet["supplement"][0]["ref"] = HEAD
        proposal.update(status="unresolved")
        self.assertEqual(evaluate()[0],["check return"])

    def test_fenced_headings_are_not_sections(self):
        text = "# Retry\n```python\n# ignore\nrun()\n```\nresult\n# Next\n"
        row, = rc.sections("notes.md",text,"Retry",200)
        self.assertTrue(row["text"].endswith("result\n"))
        self.assertFalse(rc.sections("notes.md",text,"ignore",200))

    def test_late_supplement_keeps_return_and_suppresses_repeated_source(self):
        data = snapshot(dict(path="guide.md",diff="+add"))
        source = "x=1\n"*2000 + "def load_config():\n    return current_config()\n"
        with patch.object(context,"audit_changes",return_value={}), patch.object(
                context,"tree",return_value=({"guide.md":"100644","lib/load.py":"100644"},True)), patch.object(
                context,"read",side_effect=lambda repo,p,ref,size: source if p.endswith(".py") else "intro"):
            context.collect(Mock(github=False),data,options(),{},[])
            row, = data["_supplement"]("lib/load.py load_config")
            self.assertIn("return current_config()",row["text"])
            self.assertEqual(row["start"],2001)
            self.assertFalse(data["_supplement"]("lib/load.py load_config"))

    def test_public_entry_follows_same_module_then_import(self):
        files = {"pkg/archive.py":"from .reader import load_version\ndef archive(): return open_data()\ndef open_data(): return load_version()",
                 "pkg/reader.py":"def load_version(): return 3"}
        rows = rc.gap_definitions(dict.fromkeys(files,"100644"),"archive",HEAD,
                                  lambda p,h:files[p],[],2000)
        self.assertEqual({r["symbol"] for r in rows},{"archive","open_data","load_version"})

    def test_final_packet_preserves_requested_diff_before_optional_prose(self):
        paths = ["one.md","two.md","three.md"]
        packet = dict(files=[dict(path=p,diff="+"+("apply_layout()" if i == 0 else "example")+" " * 900)
                             for i,p in enumerate(paths)],
                      context=dict(head={},fragments=[dict(path="two.md",text="x"*4000)]),
                      file_scope=dict(docs_only=True,paths=paths),
                      modules=[dict(paths=paths,gap_id="G1",gap="apply_layout")])
        planning.fit_review("",packet,{},[],False,900,{},delivered=set())
        self.assertEqual([r["path"] for r in packet["files"]],["one.md"])
        self.assertFalse(packet["unread_files"])
        self.assertEqual(set(packet["module_only"]),set(paths[1:]))

    def test_retain_only_whole_evidence_at_prompt_limit(self):
        packet = dict(files=[],context={},file_scope=dict(docs_only=True),
                      supplement=[dict(text="good"),dict(text="x"*1000)])
        planning.fit_review("",packet,{},[],False,210,{})
        self.assertEqual(packet["supplement"],[dict(text="good")])

    def test_registry_implementations_are_reachable_and_not_duplicated(self):
        files = {"pkg/export.py": "from .writer import Writer\nfrom .other import Other\n"
                 "UNUSED = {'unknown': Other}\nFORMATS = {'csv': Writer}\n"
                 "class Export:\n    def save(self): return FORMATS['csv']()",
                 "pkg/writer.py":"class Writer:\n    def __init__(self): self._start()\n    def _start(self): pass",
                 "pkg/other.py":"class Other: pass"}
        load = Mock(side_effect=lambda p,h:files[p])
        rows = rc.gap_definitions(dict.fromkeys(files,"100644"),"pkg/export.py Export.save",
                                  HEAD,load,["pkg/export.py"],2000)
        self.assertEqual([r["symbol"] for r in rows],["registry","save","Writer"])
        self.assertEqual(load.call_count,2)
        self.assertNotIn("UNUSED", rows[0]["text"])

    def test_catalog_requires_exact_current_call_and_gap(self):
        symbol = "torch_npu.npu_moe_init_routing"
        def lookup(code, gap=symbol):
            return rc.api_references([dict(diff=code)],gap)
        self.assertIn(symbol,lookup("+"+symbol+"(x)"))
        for bad in ("-"+symbol+"(x)", "+"+symbol+"_v2(x)", "+mock."+symbol+"(x)"):
            self.assertFalse(lookup(bad))
        self.assertFalse(lookup("+"+symbol+"(x)","something_else"))

    def test_overloaded_symbol_is_not_a_new_defect(self):
        with patch("pathlib.Path.read_text",return_value='{"lib.parse": {"scope": "v2 only"}}'):
            item = rc.api_references([dict(diff=" x = lib.parse(data)")],"parse")
        self.assertEqual(item,{"lib.parse": {"scope": "v2 only"}})


class DocumentRetry(TestCase):
    def test_fair_windows_and_budget(self):
        def part(path, start, text, **kw):
            return dict(path=path, start=start, text=text, side="head", **kw)
        first = part("a.py",1,"return start()")
        late = part("b.py",5,"return stop()")
        rows = [(first,0),(part("a.py",2,"return next()"),0),
                (part("b.py",4,"return x",scope="statements"),0),(late,0)]
        cap = len(first["text"])+len(late["text"])
        self.assertEqual(rc.fair_evidence(rows, cap, ""), [first,late])
        self.assertEqual(rc.fair_evidence(rows, cap, "", [first,late]), [rows[1][0]])
        self.assertFalse(rc.fair_evidence(rows, 5, ""))

    def test_mode_requires_import_and_literal_and_document(self):
        path = "store/engine.py"
        raw = ('from .other import other\nfrom .plain import plain\n'
               'def save(mode):\n    if mode == "plain":\n'
               '        from .plain import write\n        return write()\n')
        files = {path:raw, "store/plain.py":"def write(): return True",
                 "store/other.py":"def other(): return False", "store/shadow.py":"x = 2"}
        index = dict.fromkeys(files, "100644")
        rows = rc.gap_definitions(index,"save",HEAD,lambda p,h: files[p],[path],900)
        self.assertIn("write", [r["symbol"] for r in rows])
        load = Mock(side_effect=lambda p,h: files[p])
        def modes(doc, cap=500):
            return list(rc.mode_sources([dict(path=path,text=raw)], doc,
                        {(path,HEAD):raw},HEAD,index,load,cap))
        self.assertFalse(modes("other shadow"))
        load.assert_not_called()
        self.assertFalse(modes("plain", 5))
        self.assertEqual(modes("plain")[0]["text"],files["store/plain.py"])
        index["store/plain.py"]="120000"
        self.assertFalse(modes("plain"))

    def test_cached_helper_budget(self):
        files = {"guide.md":"# usage", "lib/driver.py":
                 "def driver(): return 1\ndef unpack_record(): return 2\n"}
        data = snapshot(dict(path="guide.md",diff="+description"))
        with patch.object(context,"audit_changes",return_value={}), patch.object(
                context,"tree",return_value=(dict.fromkeys(files,"100644"),True)), patch.object(
                context,"read",side_effect=lambda repo,p,ref,size: files[p]):
            context.collect(Mock(github=False),data,options(),{},[])
            fetch = data["_document_gaps"]
            rows = fetch("driver")
            reads = data["_source_budget"]["reads"]
            extra = fetch("仍需核实unpack_record的行为", exclude=rows)
            self.assertEqual([r["start"] for r in extra],[2])
            self.assertFalse(fetch("unpack_record", exclude=rows+extra))
            self.assertEqual(data["_source_budget"]["reads"],reads)
            self.assertEqual(data["_source_budget"]["gap_chars"],len(files["lib/driver.py"]))

    def run_gap(self, kind):
        prior = dict(path="app.py", start=1, text="return decode()", side="head",ref=HEAD)
        extra = dict(path="helper.py", start=7, text="return data", side="head",ref=HEAD)
        fetch = Mock(return_value=[extra])
        data = dict(files=[], command="review fresh",_document_gaps=fetch)
        packet = dict(files=[],head=HEAD,file_scope=dict(docs_only=True), supplement=[prior])
        old = dict(path="app.py",line=1,code=prior["text"])
        new = dict(path="helper.py",line=7,code=extra["text"])
        proposals = {"G1":dict(gap="check decode", proposal=old)}
        first = dict(id="G1", status="unknown",evidence="需要 decode 实现")
        second = dict(id="G1",status="resolved",evidence="返回数据",citations=[old,new])
        opts = options()
        stats = dict(calls=2)
        if kind == "wrong": new["line"]=8
        if kind == "stale": extra["ref"]=OLD
        if kind == "duplicate": fetch.return_value=[prior]
        if kind == "uncertain": second["status"]="unknown"
        if kind == "old": second["citations"]=[old]
        if kind == "off": opts["doc_gap_retry"]=False
        if kind == "calls": stats["max_model_calls"]=3
        if kind == "tokens": stats["token_budget"]=40001
        if kind == "timeout": second=None
        invoke = Mock(side_effect=[dict(checks=[first]),dict(checks=[second]) if second else TimeoutError()])
        answer = dict(findings=[],ratings=[])
        token = agent.usage.set(stats)
        try:
            quality_gate.apply(answer,data,{},Mock(opts=opts,records=[]),invoke,None,packet,False,
                               proposals=proposals)
        finally:
            agent.usage.reset(token)
        self.assertEqual(invoke.call_count,1 if kind in ("off","calls","tokens","stale","duplicate") else 2)
        self.assertEqual(bool(answer.get("partial")),kind!="ok")
        self.assertEqual(data["_quality"]["gap_verdicts"]["G1"]["status"],
                         "resolved" if kind=="ok" else "unknown")
        self.assertEqual(len(packet["supplement"]),2 if kind=="ok" else 1)

    def test_requires_new_proof(self):
        for kind in ("ok","old","wrong","uncertain","timeout"):
            with self.subTest(kind=kind):
                self.run_gap(kind)

    def test_skip(self):
        for kind in ("off","calls","tokens","stale","duplicate"):
            with self.subTest(kind=kind):
                self.run_gap(kind)

    def test_relocated_quote_requires_exact_independent_line(self):
        code = "if remaining < 0 or remaining >= max_bytes:"
        src = dict(path="limits.py",ref=HEAD,side="head",structured=True,
                   start=80,text="# offset\n"*19+code+"\n    raise ValueError()\n")
        packet = dict(head=HEAD,files=[],supplement=[src],file_scope=dict(docs_only=True),
                      modules=[dict(gap_id="G1",gap="check bounds")])
        row = dict(id="G1",path=src["path"],code=code,line=88,status="resolved",
                   conclusion="rejects overflow",reason="range guard")
        def check(**overrides):
            return planning.gap_review(packet,dict(gap_checks=[dict(row,**overrides)]))
        self.assertIn("G1", check()[1])
        item = check()[1]["G1"]
        self.assertEqual(item["proposal"]["line"],99)
        self.assertEqual(row["line"],88)
        for line, text, ok in [(99,code,True),(100,"raise ValueError()",False),(88,code,False)]:
            verdict = dict(status="resolved",evidence="bounds enforced",
                           citations=[dict(path=src["path"],line=line,code=text)])
            self.assertEqual(quality_gate.verified_gap(item,verdict,packet),ok)
        for kw in [dict(line=81),dict(status="unresolved"),dict(code="raise ValueError()"),
                   dict(reason="unknown"),dict(path="other.py")]:
            self.assertTrue(check(**kw)[0])
        src["ref"]=OLD
        self.assertTrue(check()[0])
        src["ref"]=HEAD
        src["text"]+=code+"\n"
        self.assertTrue(check()[0])

    def test_trimmed_definitions_restored_only_for_gap(self):
        row = dict(path="routing.py",ref=HEAD,side="head",start=10,text="return 42")
        data = dict(files=[],context={},_doc_evidence=[row,row,dict(row,ref=OLD)])
        packet = dict(head=HEAD,modules=[],module_only=["guide.md"],supplement=[])
        def deliver(key="G1",limit=2000):
            return quality_gate.verification_packet(data,packet,{key:{}},limit)["supplement"]
        self.assertEqual(deliver(),[row])
        self.assertFalse(deliver(limit=20))
        self.assertFalse(deliver("N1"))
        self.assertFalse(packet["supplement"])

    def test_forwarded_package_and_shadow(self):
        src = {"lib/api.py":"from .io import run as start\ndef export(): return start()",
               "lib/io/__init__.py":"from .core import launch as run",
               "lib/io/core.py":"def launch(): return choose()\ndef choose(): return True"}
        def symbols():
            rows = rc.gap_definitions(dict.fromkeys(src,"100644"),"export",HEAD,
                                      lambda p,h:src[p],["lib/api.py"],2000)
            return {r["symbol"] for r in rows}
        self.assertEqual(symbols(),{"export","run","launch"})
        src["lib/io/__init__.py"]+="\nrun = None"
        self.assertEqual(symbols(),{"export"})

    def test_inherited_state_and_limit(self):
        raw = "from .base import Engine as Parent\nclass Driver(Parent): pass"
        files = {"pkg/start.py":raw, "pkg/base.py":"class Engine:\n    def reset(self): self.n = 0"}
        rows = [dict(path="pkg/start.py",symbol="Driver",text=raw)]
        for cap, names in [(5,[]),(200,["Engine"])]:
            linked = rc.mode_sources(rows,"", {("pkg/start.py",HEAD):raw},HEAD,
                                     dict.fromkeys(files,"100644"),lambda p,h:files[p],cap)
            self.assertEqual([r["symbol"] for r in linked],names)

    def test_verbatim_block_shared_offset(self):
        lines = ["if self.round == self.config.max_round:", "    self.round = 0", "    self.dispose()"]
        part = dict(path="job.py",ref=HEAD,side="head",text="\n".join(lines),start=302)
        packet = dict(head=HEAD,files=[],supplement=[part])
        rows = [dict(path="job.py",line=i,code=text) for i,text in enumerate(lines,298)]
        fixed = quality_gate.locate_document_block(rows,packet)
        self.assertEqual([r["line"] for r in fixed],[302,303,304])
        self.assertEqual(len(quality_gate.proof(dict(citations=fixed),packet)),3)
        self.assertEqual(quality_gate.locate_document_block(rows[:1],packet),rows[:1])
        wrong = [rows[0],dict(rows[1],code="self.round = 1"),rows[2]]
        self.assertEqual(quality_gate.locate_document_block(wrong,packet),wrong)
        packet["supplement"].append(dict(part,start=502))
        self.assertEqual(quality_gate.locate_document_block(rows,packet),rows)

    def test_opening_arm_before_elif(self):
        raw = ("def route_bytes(mode):\n    if mode == 1:\n" + "        x = 123\n"*121
               + "    elif mode == 2:\n        return route_two()\n"
               + "    else:\n" + "        x = 456\n"*950)
        rows = rc.gap_definitions({"lib.py":"100644"},"route_bytes",HEAD,
                                  lambda p,h:raw,["lib.py"],6000)
        self.assertEqual([r["start"] for r in rows],[2,124])
        self.assertEqual(rows[0]["text"].count("x = 123"),121)

    def test_broad_document_request_uses_shared_limits(self):
        data = snapshot(*(dict(path=f"guide{i}.md",diff="+description") for i in range(18)))
        src = {f"guide{i}.md":"guide" for i in range(18)}
        src.update({f"service_{i}.py": f"def service_{i}():\n" + "    result = 0\n"*340
                    for i in range(12)})
        with patch.object(context,"audit_changes",return_value={}), patch.object(
                context,"tree",return_value=(dict.fromkeys(src,"100644"),True)), patch.object(
                context,"read",side_effect=lambda repo,p,ref,size: src[p]):
            context.collect(Mock(github=False),data,options(),{},[])
            rows = data["_document_gaps"](" ".join(f"service_{i}" for i in range(12)))
        budget = data["_source_budget"]
        self.assertLessEqual(budget["reads"],budget["max_reads"])
        self.assertLessEqual(budget["initial_chars"]+budget["gap_chars"],budget["max_chars"])
        self.assertGreaterEqual(len(rows),8)

    def test_class_source_and_constructor(self):
        sources = {"store/zip_reader.py":"class ZipReader:\n    def read(self): return 1",
                   "store/task.py":"class Other:\n    def __init__(self): pass\n"
                   "class Task:\n    def __init__(self): self.ready = True\n    def run(self): return self.ready"}
        def read(path, query):
            return rc.gap_definitions(dict.fromkeys(sources,"100644"),query,HEAD,
                                      lambda p,h:sources[p],[path],2000)
        self.assertEqual(read("store/zip_reader.py","store/zip_reader.py")[0]["symbol"],"ZipReader")
        rows = read("store/task.py","Task.run")
        self.assertEqual({r["start"] for r in rows},{4,5})
        self.assertNotIn("pass","".join(r["text"] for r in rows))

    def test_explicit_module_keeps_full_route(self):
        raw = "def encode(mode):\n" + "    value = 10\n"*1250 + "    return value\n"
        item, = rc.gap_definitions({"codec.py":"100644"},"codec.py encode",HEAD,
                                   lambda p,h:raw,["codec.py"],22000)
        self.assertEqual(item["text"],raw)

    def test_explicit_backend_imported_methods_and_package_definition(self):
        files = {"pkg/backend.py": "from .config import Policy\nfrom .passes import register_once\n"
                 "class Backend:\n    def compile(self):\n        register_once()\n        return Policy.mode()",
                 "pkg/config.py":"class Policy:\n    @classmethod\n    def mode(cls): return Strategy.choose()\nclass Strategy:\n    def choose(): return 'default'",
                 "pkg/passes/__init__.py":"def register_once(): return True"}
        rows = rc.gap_definitions(dict.fromkeys(files,"100644"),"pkg/backend.py",HEAD,
                                  lambda p,h:files[p],["pkg/backend.py"],5000)
        self.assertEqual({r["symbol"] for r in rows},{"Backend","mode","register_once","Strategy.choose"})

    def test_supporting_citation_does_not_move_doc_anchor(self):
        code = "return selected_backend(**params)"
        parts = [dict(path=p,ref=HEAD,side="head",structured=True,start=2,text="# test\n"+code)
                 for p in ("a.py","b.md")]
        packet = dict(head=HEAD,files=[],supplement=parts,file_scope=dict(docs_only=True))
        checks = [dict(id="N1",status="open",evidence="guard",anchor_line=2,
                       citations=[dict(path=p["path"],line=2,code=code) for p in parts])]
        out = quality_gate.verify({"N1":{}},packet,[],Mock(return_value=dict(checks=checks)),None)["N1"]
        self.assertEqual(out["anchor_line"],2)
        self.assertEqual([c["line"] for c in out["citations"]],[3,2])
        self.assertEqual(len(quality_gate.proof(out,packet)),1)

    def test_package_index_does_not_fan_out_before_named_entries(self):
        files = {"pkg/__init__.py": "from .archive import store\nfrom .media import render",
                 "pkg/archive/__init__.py":"from .internal import store",
                 "pkg/archive/internal.py":"def store(): pass",
                 "pkg/media/__init__.py":"from .reader import render",
                 "pkg/media/reader.py":"def render(): pass",
                 "pkg/send_data.py":"def send_data(): return 5"}
        load = Mock(side_effect=lambda p,h:files[p])
        rows = rc.gap_definitions(dict.fromkeys(files,"100644"),"store render send_data",HEAD,
                                  load,["pkg/__init__.py"],500,max_paths=2)
        self.assertIn("send_data",{r["symbol"] for r in rows})
        self.assertEqual(load.call_count,2)
