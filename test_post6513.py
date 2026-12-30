import json
from unittest import TestCase
from unittest.mock import Mock
from twin import Twin
import revisions
import reports
import quality_gate
from test_inline import DIFF
from test_v6 import HEAD, result, finding
from options import options
from verification.engine import Engine


class Manual(TestCase):
    def setUp(self):
        self.t = Twin(":memory:", "bot")
        self.db = self.t.db
        self.addCleanup(self.db.close)
        state = dict(head=HEAD, base="base",open={"R1-1":"issue"}, archive={})
        self.db.execute("""insert into tasks(repo,task_id,pr,sha,base,status,cmd,review_json,artifact,answer)
            values('repo','x',1,?,'base','done','review',?,'{}','original')""",(HEAD,json.dumps(state)))
        self.db.commit()
        self.row = revisions.current(self.db,"repo",1)
        self.change = dict(head=HEAD,base="base",task="x",issues={"R1-1":dict(
            status="false_positive",reason="compensation already present",comment=1)},ratings={})
        self.summary = dict(user={"id":1},id=2,body="\n".join(
            f"| {k} | {w}% | 3/3 |" for k,w in revisions.agent.DIMENSIONS
        )+"\n**100/100**\n<!-- review-twin:bot:x -->")
        self.comments = {"1":dict(id=1,user={"id":1},body="**bot · R1-1** · stale build",
                                  discussion_id="abc",resolved=True,diff_position={"start_new_line":4})}

    def prepare(self):
        return revisions.prepare(self.row,self.change,self.summary,self.comments,
            [dict(path="kernel.py",diff=DIFF)],"1","bot","fp")

    def test_preview_replay_audit(self):
        new = self.prepare()
        def save(token):
            return revisions.store(self.db,"repo",1,self.row,new,token)
        stamp=save(None)
        self.assertEqual(revisions.current(self.db,"repo",1),self.row)
        with self.assertRaises(ValueError):
            save("changed")
        self.assertEqual(save(stamp),"applied")
        self.row = revisions.current(self.db,"repo",1)
        self.assertEqual(save(stamp),"unchanged")
        self.assertIn("original",self.db.execute("select original from review_revisions").fetchone()[0])
        self.assertFalse(json.loads(self.row[3])["open"])
        self.assertEqual(reports.cached(self.db,"repo",1,"score","fp")["points"],100)

    def test_withdrawal_marker(self):
        self.comments["1"]["body"] = "**bot · R1-1 · 已撤回（误报）**"
        self.assertIn("false_positive", self.prepare()[0])
        self.comments["1"]["body"] = "**bot · R1-10 · 已撤回**"
        with self.assertRaises(ValueError):
            self.prepare()

    def test_relocate(self):
        self.change["issues"]["R1-1"].update(status="open",severity="P2",path="kernel.py",
                                             line=4,title="stale build")
        self.comments["1"]["resolved"]=False
        new = self.prepare()
        self.assertEqual(json.loads(new[0])["anchors"]["R1-1"][1],4)
        self.assertEqual(json.loads(new[3])[0]["receipt"],"abc")
        self.comments["1"]["user"]["id"]=2
        with self.assertRaises(ValueError):
            self.prepare()

    def test_manual_withdrawal_is_scoped(self):
        data=dict(files=[dict(path="kernel.py",diff=DIFF)],head=HEAD,command="review",snapshot=dict(base="base"))
        def review(previous):
            answer=result(finding(severity="P2"))
            quality_gate.apply(answer,data,previous,Engine(data,options()),Mock(return_value=dict(checks=[])),"auto",{},[])
            return answer
        root=review({})["roots"]["1"]
        previous=json.loads(self.prepare()[0])
        previous["roots"]={root:"R1-1"}
        self.assertFalse(review(previous)["findings"])
        self.assertEqual(data["_quality"]["decisions"]["N1"],"manual_false_positive")
        data["head"]="b"*40
        review(previous)
        self.assertEqual(data["_quality"]["decisions"]["N1"],"unverified")
