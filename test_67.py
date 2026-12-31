from unittest import TestCase
from unittest.mock import patch
from pathlib import Path
import tempfile
import json
import archive_review as ar
import agent
import options
import regression


class Archive(TestCase):
    def test_isolation(self):
        opts = options.options()
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp)/"dry.sqlite"
            with ar.capture(db,"../1",opts):
                ar.start(dict(head="abc",_cache=object()),None)
                ar.finish("ok",{})
                with patch.object(agent,"_invoke",return_value={"result":1}):
                    agent.invoke("prompt",None,"test")
            f, = ar.folder(db).glob("*.json")
            self.assertFalse(f.stat().st_mode & 0o077)
            rec = json.loads(f.read_text())
            self.assertNotIn("_cache",rec["data"])
            self.assertIsNone(ar.active.get())
            with patch.object(agent,"_invoke",side_effect=AssertionError):
                with self.assertRaises(RuntimeError):
                    self.replay(rec)

    def replay(self,rec):
        token = ar.active.set(dict(playback=iter(rec["calls"])))
        try:
            agent.invoke("wrong",None,"test")
        finally:
            ar.active.reset(token)

    def test_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            for i in range(2):
                ar.save(root,dict(text="x"*600000),dict(snapshot_days=1,snapshot_mb=1))
            self.assertEqual(len(list(root.glob("*.json"))),1)

import evidence_tools as et
import subprocess


class Tools(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        def git(*args):
            return subprocess.check_output(["git","-C",str(root),"-c","user.name=A","-c","user.email=a@localhost",
                                            "-c","core.hooksPath=/dev/null",*args]).decode().strip()
        git("init","-q")
        (root/"secret.py").write_text("hidden_marker")
        (root/"link.py").symlink_to("secret.py")
        def revision(value):
            (root/"route.py").write_text("def dispatch():\n    return "+value)
            git("add",".")
            git("commit","-qm",value)
            return git("rev-parse","HEAD")
        base,head=revision("False"),revision("True")
        self.data=dict(head=head,snapshot=dict(base=base,merge_base=base),files=[])
        self.store=et.Store(root,self.data)

    def test_bound(self):
        rows=self.store.ask("compare_refs",path="route.py")
        self.assertEqual([r["text"].split()[-1] for r in rows],["True","False"])
        self.assertEqual(self.store.ask("find_definition",term="dispatch")[0]["path"],"route.py")
        self.assertEqual(self.store.ask("get_evidence",term=rows[0]["id"]),rows[:1])
        for path in ("../outside.py","secret.py","config.live.json",".git/config","/etc/passwd"):
            with self.assertRaises(ValueError):
                self.store.ask("read_file",path=path)
        self.assertFalse(self.store.ask("read_file",path="link.py"))
        self.assertFalse(self.store.ask("find_references",term="hidden_marker"))
        self.assertEqual(self.store.ask("read_lines","merge_base","route.py",start=2)[0]["text"],"    return False")
        with self.assertRaises(ValueError):
            self.store.ask("read_file","main","route.py")
        with self.assertRaises(ValueError):
            self.store.ask("shell",term="id")

    def test_agent_selects_only_retrieved_rows(self):
        from investigation import execute, publish
        from unittest.mock import Mock
        q = dict(tool="compare_refs",side="head",path="route.py",term="",start=1,end=0)
        first = dict(status="search",questions=["routing"],reason="",evidence=[],requests=[q,q])
        done = dict(first,status="supported",evidence=["R0.0","R0.1","fake"])
        def trial(store):
            invoke=Mock(side_effect=[first,done])
            return execute(store,{},invoke,None,{},options.options())
        answer,rows=trial(self.store)
        self.assertEqual(answer["evidence"],["R0.0","R0.1"])
        self.assertEqual(len(self.store.history),1)
        with patch("delta.git",side_effect=AssertionError):
            saved=et.RecordedStore(self.store.history,self.data)
            self.assertEqual(trial(saved),(answer,rows))
        p={}
        publish(p,"G1",answer,rows,1000)
        self.assertEqual(p["supplement"][0]["side"],"head")
        self.assertEqual(p["research"]["G1"]["sources"][0]["side"],"base")
        self.assertFalse(et.RecordedStore(self.store.history,dict(self.data,head="a"*40)).ask(**q))

    def test_reserve(self):
        import investigation as inv
        opts=options.options()
        for info in [dict(calls=13),dict(input_tokens=310000),dict(stages={"investigate":{"input_tokens":105000}})]:
            stats=dict(token_budget=350000,max_model_calls=16,calls=0)
            stats.update(info)
            self.assertFalse(inv.available(stats,opts,1000,"before"))
        self.assertTrue(inv.available(dict(calls=5,token_budget=350000,max_model_calls=16,input_tokens=171000),opts,5000,"after"))

    def test_followup_preserves_findings_and_requires_proof(self):
        from investigation import followup
        from unittest.mock import Mock
        import planning
        opts=options.options()
        original=dict(partial=True,gap="routing",findings=[dict(title="original")],ratings=[dict(value="unknown")])
        for issue in ("missing","dropped","valid"):
            packet=dict(head=self.data["head"],files=[])
            req=dict(tool="read_lines",path="route.py",start=1,end=2,side="head",term="")
            first=dict(status="search",reason="check",questions=[],requests=[req],evidence=[])
            last=dict(first,status="supported",evidence=["R0.0"])
            check=dict(id="G1",path="route.py",status="resolved",claims=["enabled"],reason="ok",conclusion="ok",
                       quote="def dispatch():" if issue!="missing" else "fake")
            result=dict(original,gap_checks=[check],gap="",partial=False,ratings=[dict(value="3")])
            if issue=="dropped":
                result["findings"]=[]
            updated=followup(dict(_tools=self.store),packet,original,Mock(side_effect=[first,last,result]),None,dict(calls=0,token_budget=350000),opts)
            self.assertEqual(updated["partial"],issue!="valid")
            if issue=="valid":
                self.assertIn("G1",planning.gap_review(packet,updated)[1])

    def test_no_wrong_side_proof(self):
        import investigation as inv
        base=self.data["snapshot"]["base"]
        src=dict(path="route.py",side="base",ref=base,id="R0.1",text="return False")
        group=dict(status="supported",require_base=True,sources=[src])
        p=dict(self.data,research={"G1":group})
        for ref,quote,ok in [(base,"return False",True),(base,"return True",False),(self.data["head"],"return False",False),(base,"",False)]:
            src["ref"]=ref
            v=dict(id="G1",status="resolved",comparison=[dict(id="R0.1",quote=quote)] if quote else [])
            inv.validate_comparison(v,p)
            self.assertEqual(v["status"]=="resolved",ok)
        group.update(status="conflict",require_base=False)
        v=dict(id="G1",status="resolved")
        inv.validate_comparison(v,p)
        self.assertEqual(v["status"],"unknown")
        q=dict(gap_verdicts=dict(G1=v))
        inv.classify(p,{},q)
        self.assertEqual(q["investigation_states"]["G1"],"EVIDENCE_CONFLICT")
