import json
import tempfile
import uuid
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import agent
from twin import Twin
from scheduler import serve
from test_scheduler import Fake
from test_skills import answer


class SessionTest(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db=Path(temp.name)/'test.sqlite'
        self.repo=Fake()
        self.repo.requests=[(1,'review')]
        self.calls=[]
        self.sid=str(uuid.uuid4())
        self.missing=False
        self.response=answer()
        self.response.update(findings=['price.py bug'],followup=[])
        self.response['ratings'][1]['value']='0'
        self.restart()

    def restart(self):
        self.t=Twin(self.db,'bot',True,lambda data:agent.review(data,'/usr/bin/true'))
        self.addCleanup(self.t.db.close)

    def cli(self,cmd,**kwargs):
        self.calls.append((cmd,kwargs))
        out=Path(cmd[cmd.index('-o')+1])
        if 'route.json' in cmd[cmd.index('--output-schema')+1]:
            self.assertIn('--ephemeral',cmd)
            self.assertNotIn('resume',cmd)
            out.write_text('{"operators":[],"uncertain":false,"topics":[]}')
            return SimpleNamespace(returncode=0)
        if 'verify.json' in cmd[cmd.index('--output-schema')+1]:
            self.assertIn('--ephemeral',cmd)
            out.write_text(json.dumps(dict(checks=self.response['followup'])))
            return SimpleNamespace(returncode=0)
        if self.missing and 'resume' in cmd:
            return SimpleNamespace(returncode=1,stdout='',stderr='no rollout found for thread id '+cmd[-2])
        out.write_text(json.dumps(self.response))
        return SimpleNamespace(returncode=0,stdout=json.dumps({'type':'thread.started','thread_id':self.sid}))

    def run_round(self):
        with patch('agent.subprocess.run',self.cli):
            return serve(self.t,[self.repo],True)

    def next_round(self):
        self.repo.requests.append((1,'recheck'))
        self.response=answer()
        self.response.update(followup=[dict(id='R1-1',status='fixed',evidence='price.py:2')])

    def test_restart(self):
        self.assertEqual(self.run_round(),0)
        self.t.db.close()
        self.restart()
        self.next_round()
        self.assertEqual(self.run_round(),0)
        a,b=self.calls[1],self.calls[3]
        self.assertNotIn('--ephemeral',a[0])
        self.assertIn('resume',b[0])
        self.assertNotIn('--last',b[0])
        self.assertEqual(b[0][-2],self.sid)
        self.assertEqual(a[1]['cwd'],b[1]['cwd'])
        self.assertTrue(b[1]['cwd'].exists())
        self.assertIn('price.py bug',b[1]['input'])
        self.assertEqual(self.t.db.execute('SELECT session_id FROM pr_sessions').fetchall(),[(self.sid,)])
        text=self.t.db.execute("SELECT answer FROM tasks WHERE cmd='recheck'").fetchone()[0]
        self.assertIn('+25 分',text)
        self.assertIn('已修复',text)
        self.assertNotIn(self.sid,text)

    def test_missing(self):
        self.run_round()
        self.next_round()
        self.missing=True
        self.sid=str(uuid.uuid4())
        self.assertEqual(self.run_round(),0)
        self.assertNotIn('resume',self.calls[-1][0])
        self.assertIn('price.py bug',self.calls[-1][1]['input'])
        self.assertEqual(self.t.db.execute('SELECT session_id FROM pr_sessions').fetchone()[0],self.sid)

    def test_wrong_id(self):
        self.run_round()
        original=self.sid
        self.next_round()
        self.sid=str(uuid.uuid4())
        self.assertEqual(self.run_round(),1)
        self.assertEqual(self.t.db.execute('SELECT session_id FROM pr_sessions').fetchone()[0],original)
        self.assertEqual(self.repo.posts,[1])

    def test_isolation(self):
        self.run_round()
        self.repo.requests.append((2,'review'))
        self.sid=str(uuid.uuid4())
        self.run_round()
        self.assertNotEqual(self.calls[1][1]['cwd'],self.calls[3][1]['cwd'])
        self.assertNotIn('resume',self.calls[3][0])
        self.assertNotIn('price.py bug',self.calls[3][1]['input'])

    def test_partial(self):
        self.run_round()
        self.next_round()
        self.response['partial']=True
        self.run_round()
        row=self.t.db.execute("SELECT answer,review_json FROM tasks WHERE cmd='recheck'").fetchone()
        self.assertIn('待核实',row[0])
        self.assertNotIn('R1-1',json.loads(row[1])['open'])
        self.assertIn('已修复',row[0])
        self.assertIsNone(json.loads(row[1])['score'])

    def test_no_fallback_on_limits(self):
        self.run_round()
        self.next_round()
        old=self.cli
        def limited(cmd,**kw):
            if 'resume' in cmd:
                return SimpleNamespace(returncode=1,stdout='',stderr='429 Too Many Requests')
            return old(cmd,**kw)
        self.cli=limited
        self.assertEqual(self.run_round(),1)
        self.assertEqual(self.repo.posts,[1])
        self.assertEqual(self.t.db.execute("SELECT error FROM tasks WHERE cmd='recheck'").fetchone()[0],'RateLimited')
