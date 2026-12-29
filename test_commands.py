from regression_fixtures import assert_help
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock,patch
import agent
import delta
from test_inline import issue,DIFF
from test_scheduler import Fake
from test_skills import answer
from twin import Twin,command


class Commands(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo=Fake()
        self.repo.post=Mock()
        self.repo.post_inline=Mock(return_value={'id':'receipt'})
        self.repo.changes=Mock(return_value=([dict(path='kernel.py',diff=DIFF)],0))
        self.t=Twin(Path(tmp.name)/'commands.sqlite','bot',True)
        self.addCleanup(self.t.db.close)
        self.calls=[]
        self.extra=[]
        self.delta=[dict(path='kernel.py',diff='@@ -3 +3 @@\n-old\n+bad()')]
        self.reply=answer()
        self.reply.update(findings=[issue()],followup=[])
        self.reply['ratings'][1].update(value='2',details=['wrong call may break the input'],refs=['N1'])
        self.repo.scan=self.scan
        for name,fn in [('agent.invoke',self.invoke),('delta.fetch',self.fetch)]:
            stub=patch(name,side_effect=fn)
            stub.start()
            self.addCleanup(stub.stop)

    def scan(self,since,cursors):
        for i,(cmd,sha) in enumerate(self.repo.requests):
            yield 1,dict(id=str(i),body='@bot '+cmd,user={'id':7},created_at='2099-01-01T00:00:00Z',_head=sha,_base='base')

    def fetch(self,path,repo,n,old,new):
        self.extra.append((old,new))
        return self.delta

    def invoke(self,prompt,path,schema):
        self.calls.append(schema)
        if schema=='verify.json':
            return {'checks':[dict(id='R1-1',status='open',evidence='kernel.py:3')]}
        if schema=='summary.json':
            return dict(purpose='purpose',changes=['change'],impact='impact')
        if schema=='route.json':
            return dict(operators=[],topics=[],uncertain=False)
        memory=agent.review_memory.current.get()
        if not memory.ephemeral:
            memory.sid='00000000-0000-0000-0000-000000000001'
        if schema=='incremental.json':
            self.packet=json.loads(prompt.rsplit('\n',1)[1])
            return dict(findings=[],followup=[],partial=False,gap='')
        return self.reply

    def send(self,cmd,sha='a'):
        self.repo.version=sha
        self.repo.requests.append((cmd,sha))
        self.t.poll(self.repo)
        self.t.drain(self.repo)
        status,text=self.t.db.execute('SELECT status,answer FROM tasks ORDER BY rowid DESC LIMIT 1').fetchone()
        self.assertEqual(status,'done')
        return text

    def baseline(self):
        return delta.baseline(self.t.db,self.repo.key,1)

    def test_help(self):
        assert_help(self,self.send('help'),'bot')
        for cmd in ('score','summary','incremental','recheck','review'):
            self.assertEqual(command('bot','@bot '+cmd.upper()),cmd)
        self.assertIsNone(command('bot','@bot score extra'))
        self.assertFalse(self.calls)

    def test_summary(self):
        self.assertIn('impact',self.send('summary'))
        self.send('summary')
        self.send('summary','b')
        self.assertEqual(self.calls,['summary.json']*2)
        self.assertIsNone(self.baseline())
        self.repo.post_inline.assert_not_called()

    def test_review_scoring(self):
        self.send('review')
        report=self.send('score')
        self.assertIn('R1-1',report)
        self.assertIn('kernel.py:3',report)
        self.assertIn('8.33',report)
        self.assertIn('92/100',report)
        self.assertIn('wrong call may break',report)
        self.assertEqual(self.calls,['route.json','schema.json'])
        self.repo.post_inline.assert_called_once()

    def test_assessment_persisted(self):
        self.send('review')
        raw,report,record=self.t.db.execute("SELECT m.data,t.artifact,t.review_json FROM telemetry m JOIN tasks t USING(repo,task_id)").fetchone()
        assessment=json.loads(raw)["assessment"]
        self.assertEqual(assessment,json.loads(report)["assessment"])
        self.assertEqual(assessment["links"][0]["refs"],["R1-1"])
        self.assertEqual(assessment["verdict"],"建议暂缓合入")
        self.assertEqual(assessment["snapshot"],json.loads(record)["assessment"]["snapshot"])
        self.assertEqual(json.loads(record)["risks"]["R1-1"][0],"P1")

    def test_score_only(self):
        text=self.send('score')
        self.assertEqual(self.send('score').split('<!--')[0],text.split('<!--')[0])
        self.assertEqual(self.calls.count('schema.json'),1)
        self.assertIn('本次评分依据',text)
        self.assertEqual(self.t.db.execute('SELECT count(*) FROM pr_sessions').fetchone()[0],0)
        self.assertIsNone(self.baseline())
        self.repo.post_inline.assert_not_called()

    def test_no_changes(self):
        self.assertIn('没有检视基线',self.send('incremental'))
        self.assertIn('暂无新增',self.send('incremental'))
        self.assertEqual(self.calls.count('schema.json'),1)
        self.assertFalse(self.extra)

    def test_independent(self):
        self.send('review')
        self.send('summary','b')
        self.send('score','c')
        self.assertEqual(self.baseline()[0],'a')
        text=self.send('incremental','d')
        self.assertIn('增量检视',text)
        self.assertNotIn('评分',text)
        self.assertNotIn('full_files',self.packet['pr'])
        self.assertEqual(self.packet['pr']['files'],self.delta)
        self.assertEqual(self.extra,[('a','d')])
        self.assertEqual(self.baseline()[0],'d')
        self.send('score','d')
        self.assertEqual(self.calls.count('schema.json'),3)

    def test_unrelated(self):
        self.send('review')
        self.delta=[dict(path='other.py',diff='@@ -0,0 +1 @@\n+text')]
        self.assertIn('本轮未涉及：R1-1',self.send('incremental','b'))
        self.assertEqual(self.packet['previous']['open'],{})
        saved=json.loads(self.t.db.execute('SELECT review_json FROM tasks ORDER BY rowid DESC LIMIT 1').fetchone()[0])
        self.assertIn('R1-1',saved['open'])

    def test_empty(self):
        self.send('review')
        self.delta=[]
        self.assertIn('没有净变化',self.send('incremental','b'))
        self.assertEqual(self.baseline()[0],'b')

    def test_rewrite(self):
        self.send('review')
        with patch('delta.fetch',side_effect=delta.Unavailable()):
            self.assertIn('完整检视',self.send('incremental','b'))
        self.assertEqual(self.calls.count('schema.json'),2)

    def test_no_score_for_partial(self):
        self.reply.update(partial=True,gap='need proof')
        report=self.send('score')
        self.assertIn('暂不评分',report)
        self.assertIn('need proof',report)

    def test_git(self):
        with TemporaryDirectory() as temp:
            def git(*args):
                return subprocess.check_output(['git','-c','user.name=fixture','-c','user.email=test@example.invalid',
                                                '-c','commit.gpgsign=false','-c','core.hooksPath=/dev/null',*args],cwd=temp)
            git('init','-q')
            versions=[]
            for text in ['base','a','b','base']:
                Path(temp,'sample.txt').write_text(text+'\n')
                git('add','sample.txt')
                git('commit','-qm',text)
                versions.append(git('rev-parse','HEAD').decode().strip())
            change=delta.compare(temp,versions[0],versions[2])
            self.assertIn('+b',change[0]['diff'])
            self.assertNotIn('+a',change[0]['diff'])
            self.assertEqual(delta.compare(temp,versions[0],versions[3]),[])
            with self.assertRaises(delta.Unavailable):
                delta.compare(temp,versions[2],versions[1])

    def test_incremental_line_and_scope(self):
        self.reply['ratings'][1].update(value='3',refs=[],details=[],evidence='')
        self.reply.update(findings=[])
        self.send('review')
        invoke=self.invoke
        def fake(prompt,path,schema):
            if schema=='incremental.json':
                return dict(findings=[issue()],followup=[],partial=False,gap='')
            return invoke(prompt,path,schema)
        with patch('agent.invoke',fake):
            self.send('incremental','b')
            self.repo.post_inline.assert_called_once()
            self.repo.changes.return_value=([dict(path='other.py',diff=DIFF)],0)
            self.assertIn('wrong call',self.send('incremental','c'))
            self.repo.post_inline.assert_called_once()

    def test_incremental_partial(self):
        self.send('review')
        invoke=self.invoke
        def fake(prompt,path,schema):
            if schema=='incremental.json':
                return dict(findings=[],followup=[],partial=True,gap='missing')
            return invoke(prompt,path,schema)
        with patch('agent.invoke',fake):
            self.send('incremental','b')
        self.assertEqual(self.baseline()[0],'a')

    def test_failed_post(self):
        self.send('review')
        self.repo.post.side_effect=TimeoutError
        self.repo.version='b'
        self.repo.requests.append(('incremental','b'))
        self.t.poll(self.repo)
        self.t.drain(self.repo)
        self.assertEqual(self.baseline()[0],'a')

    def test_refresh_on_metadata_change(self):
        self.send('summary')
        original=self.repo.head
        def changed(n):
            sha=original(n)
            self.repo.snapshot['title']='new title'
            return sha
        self.repo.head=changed
        self.send('summary')
        self.assertEqual(self.calls.count('summary.json'),2)
