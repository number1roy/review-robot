"""No remote repository or model required."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch, Mock
import json
import sqlite3
import subprocess

import agent
import context
import delta
import inline
import sync_review as sync
from options import options
from platforms import Repo
from regression_fixtures import module_reply
from review_memory import Memory
from test_v6 import result, HEAD
from twin import Twin


class Integration(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = Twin(self.root/"test.sqlite", "bot")
        self.addCleanup(self.db.db.close)
        self.git("init", "-q")
        self.write("research/README.md", "python old.py")
        self.base = self.commit("base")
        self.git("checkout", "-qb", "dev")
        for n in range(5):
            self.write(f"upstream/t{n}.py", "inherited()")
        self.write("resolve.py", "upstream()")
        self.dev = self.commit("dev")
        self.git("checkout", "-qb", "experiment", self.base)
        self.write("research/README.md", "python new.py")
        self.commit("move")
        self.git("merge", "--no-commit", "--no-ff", self.dev)
        self.write("resolve.py", "custom()")
        self.commit("merge")
        self.write("research/latest.py", "x=1")
        self.head = self.commit("latest")
        self.repo = Mock(spec=Repo)
        self.repo.key = "gitcode:Ascend/MindIE-SD"
        self.repo.github = False
        self.repo.changes.return_value = ([dict(path="upstream/t0.py",diff="+inherited()")],101)
        self.repo.manifest = []
        self.meta = dict(base=self.base, merge_base=self.base, base_ref="experimental", title="archive")
        self.plan = sync.inspect(self.root, self.base, self.head, self.dev)

    def write(self, path, text):
        file = self.root/path
        file.parent.mkdir(exist_ok=True)
        file.write_text(text+"\n")

    def git(self, *args):
        return subprocess.check_output(["git","-c","user.name=fixture","-c","user.email=test@example.org",
            "-c","core.hooksPath=/dev/null","-c","commit.gpgsign=false",*args], cwd=self.root,
            stderr=subprocess.PIPE).decode().strip()

    def commit(self, msg):
        self.git("add", "research", *[p for p in ("upstream","resolve.py") if (self.root/p).exists()])
        self.git("commit","-qm",msg)
        return self.git("rev-parse","HEAD")

    def test_reverted_upstream_change(self):
        self.write("research/README.md","python old.py")
        head = self.commit("revert")
        # The README now equals both parents. A deleted dev-only path
        # instead differs from dev but is absent on both target and head.
        self.git("rm","-q","upstream/t0.py")
        head = self.commit("omit upstream file")
        with self.assertRaises(delta.Unavailable):
            sync.inspect(self.root,self.base,head,self.dev)

    def test_provenance(self):
        plan = self.plan
        self.assertEqual(len(plan["imported"]),5)
        self.assertEqual(plan["info"]["overlap"], ["resolve.py"])
        self.assertEqual(plan["info"]["latest"],1)
        self.assertEqual(plan["files"][0]["path"], "research/latest.py")
        self.assertEqual(plan["anchors"]["resolve.py"], {1:"custom()"})
        with self.assertRaises(delta.Unavailable):
            sync.inspect(self.root,self.base,self.head,self.base)
        with patch.object(sync, "fetch", side_effect=delta.Unavailable()) as fetch:
            for meta in (dict(self.meta, base_ref="dev"), self.meta):
                self.assertIsNone(sync.detect(self.db.path,self.repo,1,meta,self.head,101))
            self.assertEqual(fetch.call_count,1)

    def test_prior_origins(self):
        key = "R1-1"
        prior = dict(head=self.base, ids={"1":key}, open={key:"`research/README.md` · old",
                     "R1-2":"upstream"},anchors={"R1-2":["upstream/t0.py",1]})
        self.db.db.execute("INSERT INTO tasks(repo,task_id,pr,sha,status,review_json) VALUES(?,?,?,?,?,?)",
                            (self.repo.key,"1",1,self.base,"done",json.dumps(prior)))
        memory = Memory(self.root,prior)
        old = sync.partition_history(self.db.db,dict(repository=self.repo.key,pr=1),self.plan,memory)
        self.assertEqual(old["first_seen"][key],self.base)
        self.assertEqual(list(old["open"]),[key])
        self.assertEqual(old["anchors"][key][0],"research/README.md")
        memory.result = dict(open={})
        sync.restore_history(self.plan,memory)
        self.assertEqual(memory.result["open"],{"R1-2":"upstream"})

    def test_partial_fresh_can_resume_after_full_review(self):
        import twin
        repo = self.repo
        repo.head.return_value = self.head
        repo.snapshot = self.meta
        bot = self.db
        bot.publish = True
        policy = twin.digest([twin.VERSION,agent.REVIEW_ID,twin.rules.LOCK["commit"],bot.opts])
        for i, (cmd, baseline) in enumerate([("review",1), ("review fresh",0)]):
            bot.db.execute("""INSERT INTO tasks(repo,task_id,pr,sha,base,materials,review_policy,
                cmd,status,answer,baseline,completed,artifact_kind,artifact)
                VALUES(?,?,1,?,?,?, ?,?,'done','ok',?,?,'score',?)""",
                (repo.key,str(i),self.head,self.base,"fp",policy,cmd,baseline,i,
                 json.dumps({"integration":{"files":i+1,"total":3}})))
        for cid in ("new","again"):
            bot.db.execute("INSERT INTO tasks(repo,task_id,pr,cmd) VALUES(?,?,1,'review')",(repo.key,cid))
        with patch("events.current",return_value=True), patch.object(bot,"materials",return_value=("fp",[])), \
             patch.object(bot,"generate",return_value=("progress",None,False,None,None,None)) as generate:
            self.assertEqual(bot.perform(repo,"new",1,"review",None,None),"done")
            generate.assert_called_once()
            bot.db.execute("UPDATE tasks SET baseline=1 WHERE task_id='1'")
            self.assertEqual(bot.perform(repo,"again",1,"review",None,None),"duplicate")

    def test_twin(self):
        def invoke(prompt,path,schema):
            body = json.loads(prompt.splitlines()[-1])
            if schema == "route.json":
                return dict(operators=[],topics=[],uncertain=False)
            if schema == "module.json":
                self.assertFalse(any(f["path"] in self.plan["imported"] for f in body["files"]))
                self.assertIn("python new.py", body["context"]["head"]["research/README.md"])
                return module_reply()
            self.assertEqual(schema,"schema.json")
            self.assertEqual([f["path"] for f in body["pr"]["files"]],["research/latest.py"])
            return result()
        def read(repo,p,sha,limit):
            return self.git("show",sha+":"+p)+"\n"
        index = {x["path"]:"100644" for x in self.plan["files"]}
        with patch.object(sync,"fetch",return_value=self.plan), patch.object(context,"read",read), \
             patch.object(context,"tree",return_value=(index,True)), patch.object(agent,"invoke",invoke):
            text,m,advance,_,_,audit = self.db.generate(self.repo,1,"review",self.head,self.meta,[])
        self.assertIn("3/3",text)
        self.assertEqual(audit["integration"]["files"],3)
        self.assertTrue(advance)
        self.assertTrue(m.result["integration"])


class Resume(TestCase):
    def test_synthesis_overflow_preserves_candidates(self):
        plan = dict(info={}, history=set())
        data = dict(_sync=plan, _progress=dict(files=1,total=1))
        packet = dict(context={})
        rows = [dict(contracts="c"*900, findings=[dict(severity="P1",code="x"*3000)])]
        sync.prepare_main(data,packet,rows,"",dict(session_input_limit=6500))
        self.assertTrue(plan["abridged"])
        self.assertEqual(packet["modules"],[])
        self.assertEqual(len(rows[0]["findings"]),1)
        self.assertEqual(len(rows[0]["contracts"]),900)

    def test_verification_excludes_unread(self):
        import quality_gate
        data = dict(_sync=dict(history={"old"},visible={"seen"}),context={},
                    files=[dict(path=p) for p in ("old","seen","unread","candidate")])
        out = quality_gate.verification_packet(data,dict(modules=[]),
            {"S1":dict(path="candidate")},50000)
        self.assertEqual([f["path"] for f in out["files"]],["old","candidate","seen"])

    def test_windows(self):
        body = "@@ -0,0 +1,15 @@\n"+"".join(f"+line {i}\n" for i in range(15))
        f = dict(path="p.py",created=True,diff=body)
        parts = sync.pieces(f,95)
        self.assertGreater(len(parts),1)
        self.assertEqual({n:s for p in parts for n,s in inline.additions(p["diff"]).items()},
                         inline.additions(body))
        self.assertEqual(sync.pieces(dict(f,diff="@@ -0,0 +1 @@\n+"+"x"*300),95),[])
        self.assertFalse(sync.pieces(dict(f,created=False),40))

    def test_uncertain_route_does_not_starve_later_groups(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        files = [dict(path=p,diff="+"+"x"*65) for p in ("a.py","b.py","c.py")]
        data = dict(_sync=dict(info={},db=db,identity=HEAD,inherited={}),files=files,command="review")
        packet = dict(file_scope={"paths":[f["path"] for f in files]},context={})
        def route(view, path):
            return [],[],view["files"][0]["path"]=="a.py"
        for _ in range(4):
            rows = sync.run_batches(data,packet,dict(options(),module_chars=100,max_modules=1),
                None,lambda *args:module_reply(),"auto","",route,None)
        self.assertEqual([r["paths"] for r in rows],[["b.py"],["c.py"]])
        self.assertEqual(data["_progress"]["deferred"],{"routing":1})
        self.assertEqual(data["_progress"]["files"],2)

    def test_resume_and_refresh(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        opts = dict(options(),module_chars=100,max_modules=1)
        files = [dict(path=f"mod/{i}.py",diff="+"+"x"*60) for i in range(3)]
        plan = dict(info={},db=db,identity=HEAD,inherited={})
        data = dict(_sync=plan,files=files,command="review")
        packet = dict(file_scope={"paths":[f["path"] for f in files]},context={})
        invoke = Mock(side_effect=lambda *args:module_reply())
        def run():
            return sync.run_batches(data,packet,opts,None,invoke,"auto","",
                                    lambda *args:([],[],False),None)
        self.assertEqual(len(run()),1)
        self.assertEqual(data['_progress']['files'],1)
        self.assertEqual([len(run()) for _ in range(3)],[2,3,3])
        self.assertEqual(invoke.call_count,3)
        plan["identity"]="new"
        self.assertEqual(len(run()),1)
        data["command"]="review fresh"
        self.assertEqual(len(run()),1)

    def test_latest_does_not_complete_full_file(self):
        plan = dict(done=set(), history=set(), anchors={"a.py":{}})
        data = dict(_sync=plan, files=[dict(path="a.py",created=True)], _progress={})
        packet = dict(files=[dict(path="a.py",latest_only=True)],context={})
        sync.account(data,packet)
        self.assertEqual(data["_progress"]["latest_sent"],1)
        self.assertEqual(packet["unread_files"],["a.py"])
        answer = result(dict(path="a.py",side="new",line=1,code="x"))
        sync.finalize(data,answer,packet)
        self.assertTrue(answer["partial"])
        self.assertEqual(answer["findings"][0]["side"],"none")

    def test_p2_reaches_verification(self):
        from test_v6 import finding
        import planning
        a = result()
        m = module_reply(findings=[finding(severity="P2",verification_required=False)])
        self.assertEqual(planning.carry_risks(a,[m]),{})
        self.assertEqual(planning.carry_risks(a,[m],include_p2=True),{1:"S1"})
        self.assertEqual(len(a["findings"]),1)

    def test_test_report(self):
        meta = dict(body="# Test Report\n"+HEAD+"\n| CPU | 449 项通过，158 项跳过 |\n**历史记录**\n| CPU | 451 项通过，1 项跳过 |")
        self.assertIn("449",sync.test_report(meta,HEAD))
        self.assertNotIn("451",sync.test_report(meta,HEAD))
        self.assertFalse(sync.test_report(meta,"b"*40))

    def test_prior_markdown(self):
        from source_budget import compare_citation
        self.assertIs(compare_citation("guide.md","old\nold","new\nnew",2,"new"),False)
        self.assertIsNone(compare_citation("guide.md","new\nold","new\nnew",2,"new"))
