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
