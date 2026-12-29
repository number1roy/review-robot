from regression_fixtures import assert_help
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import agent
from platforms import Repo
from twin import Twin, command


def comment(cid, text='@alex-ai review', user=7, date='2099-01-01T00:00:00Z'):
    return dict(id=cid, body=text, user={'id':user}, created_at=date, issue_url='https://api.github.com/repos/a/b/issues/12')


class Flow(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, GITHUB_TOKEN='secret1', GITCODE_TOKEN='secret2')
        self.env.start()
        self.addCleanup(self.env.stop)
        self.run = Mock(return_value='90/100')
        self.t = Twin(':memory:', 'alex-ai', True, self.run)
        self.addCleanup(self.t.db.close)
        self.rows = [comment('abc')]
        self.posts = []
        self.repo('github')

    def repo(self, platform):
        self.r = Repo({'platform':platform, 'repo':'a/b', 'allowed_ids':['7']})
        self.r.api = Mock(side_effect=self.api)

    def api(self, route, body=None, **params):
        if body:
            self.posts.append((route,body['body']))
            return {'id':19}
        if route == '/pulls':
            return [{'number':12}]
        if route == '/pulls/12':
            return {'state':'open','head':{'sha':'aaa'}}
        if route.endswith('/comments'):
            page = params['page']
            return self.rows[100*(page-1):100*page]
        if route == '/pulls/12/files':
            diff = '+x' if self.r.github else {'diff':'+x'}
            return [{'filename':'a.py','patch':diff}]
        raise AssertionError(route)

    def cycle(self):
        self.t.poll(self.r)
        self.t.drain(self.r)

    def status(self):
        return self.t.db.execute('SELECT status FROM tasks').fetchone()[0]

    def test_github(self):
        self.cycle()
        self.cycle()
        self.assertIn('since',self.r.api.call_args_list[0].kwargs)
        self.assertEqual(self.posts[0][0],'/issues/12/comments')
        self.assertIn('90/100',self.posts[0][1])
        self.assertEqual(len(self.posts),1)
        self.run.assert_called_once()

    def test_gitcode(self):
        self.repo('gitcode')
        self.cycle()
        self.assertEqual(self.run.call_args.args[0]['files'][0]['diff'],'+x')
        self.assertEqual(self.posts[0][0],'/pulls/12/comments')
        self.rows = [comment(i,'普通评论') for i in range(101)] + [comment('new','@alex-ai recheck')] + self.rows
        self.cycle()
        self.assertEqual(self.run.call_count,2)
        self.assertEqual(self.run.call_args.args[0]['command'],'recheck')
        self.r.api.reset_mock()
        self.cycle()
        self.assertEqual(self.r.api.call_count,2)

    def test_gitcode_no_change(self):
        self.t.opts['detect_comment_edits']=False
        self.repo('gitcode')
        pr={'number':12,'updated_at':'2020-01-01T00:00:00Z','notes':2}
        self.r.api.side_effect=lambda route,**kw: [pr] if route=='/pulls' else self.api(route,**kw)
        self.cycle()
        self.cycle()
        self.assertEqual(self.r.api.call_count,2)
        pr['notes']=3
        self.cycle()
        self.run.assert_called_once()
        self.r.api.reset_mock()
        self.cycle()
        self.assertEqual(self.r.api.call_count,1)
        with patch('platforms.time.time',return_value=4102444800):
            self.cycle()
        self.assertEqual(self.r.api.call_count,3)
        self.run.assert_called_once()

    def test_gitcode_baseline(self):
        self.repo('gitcode')
        self.rows = [comment(i,date='2020-01-01T00:00:00Z') for i in range(200)]
        self.cycle()
        self.assertEqual(self.r.api.call_count,2)
        self.run.assert_not_called()
        self.rows.insert(0,comment('fresh'))
        self.cycle()
        self.assertEqual(len(self.posts),1)

    def test_unreadable(self):
        self.r.changes=Mock(return_value=([],1))
        self.cycle()
        self.run.assert_not_called()
        self.assertIn('未评分',self.posts[0][1])

    def test_same_id_different_platforms(self):
        self.cycle()
        self.repo('gitcode')
        self.cycle()
        self.assertEqual(len(self.posts),2)

    def test_strict(self):
        for s in ['> @alex-ai review','@alex-ai reviews','@alex-ai review\nother','@alex-ai review; ls']:
            self.assertIsNone(command('alex-ai',s))
        self.assertEqual(command('alex-ai',' @Alex-AI REVIEW '),'review')

    def test_public_mention(self):
        self.r = Repo({'platform':'gitcode','repo':'Ascend/MindIE-SD','allowed_ids':['*']})
        self.r.api = Mock(side_effect=self.api)
        self.t.name='alex-ai'
        self.rows=[comment(10,'@alex-ai',101), comment(11,'@alex-ai review',202),
                   comment(12,'> @alex-ai',303),comment(13,'@alex-aiX',404),
                   comment(14,'@alex-ai; exec',505)]
        self.cycle()
        self.cycle()
        self.run.assert_called_once()
        self.assertEqual(len(self.posts),2)
        self.assertIn('review fresh',self.posts[-1][1])
        self.assertEqual(set(self.t.db.execute('SELECT status FROM tasks')), {('duplicate',),('done',)})
        self.assertEqual(self.run.call_args.args[0]['command'],'review')
        self.assertIn('alex-ai',self.posts[0][1])

    def test_private_mention(self):
        self.rows=[comment(1,'@alex-ai',8),comment(2,'@alex-ai',7)]
        self.cycle()
        self.run.assert_called_once()

    def test_idle(self):
        self.rows = [comment(1,user=8),comment(2,date='2020-01-01T00:00:00Z'),comment(3,'hi')]
        self.cycle()
        self.run.assert_not_called()
        self.assertFalse(self.posts)

    def test_help(self):
        self.rows = [comment(1,'@alex-ai help')]
        self.cycle()
        self.run.assert_not_called()
        assert_help(self,self.posts[0][1],'alex-ai')

    def test_preview(self):
        self.t.publish=False
        with patch('builtins.print') as show:
            self.cycle()
            show.assert_called_once()
        self.assertFalse(self.posts)

    def test_stale(self):
        self.r.head=Mock(side_effect=['a','b'])
        self.cycle()
        self.assertEqual(self.status(),'stale')
        self.assertFalse(self.posts)

    def test_ordinary_issue(self):
        self.r.head=Mock(side_effect=HTTPError('',404,'',{},None))
        self.cycle()
        self.assertEqual(self.t.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0],0)
        self.run.assert_not_called()

    def advance_retry(self, expected):
        import time
        ready=self.t.db.execute('SELECT ready FROM tasks').fetchone()[0]
        self.assertAlmostEqual(ready-time.time(), expected, delta=2)
        with self.t.db:
            self.t.db.execute('UPDATE tasks SET ready=0')

    def test_retry_post(self):
        original=self.r.post
        self.r.post=Mock(side_effect=TimeoutError)
        self.cycle()
        self.advance_retry(60)
        self.r.post=original
        self.cycle()
        self.run.assert_called_once()
        self.assertEqual(len(self.posts),1)

    def test_lost_ack(self):
        def lost(n,body):
            self.rows.append(comment(5,body))
            raise TimeoutError
        self.r.post=Mock(side_effect=lost)
        self.cycle()
        self.advance_retry(60)
        self.cycle()
        self.assertEqual(self.status(),'done')
        self.r.post.assert_called_once()

    def test_retry_limit(self):
        self.run.side_effect=TimeoutError
        for delay in (60,120,240):
            self.cycle()
            self.advance_retry(delay)
        self.cycle()
        self.assertEqual(self.status(),'failed')
        self.assertEqual(self.run.call_count,4)

    def test_rollback(self):
        def broken(since, cursors):
            yield 12,self.rows[0]
            raise TimeoutError
        with patch.object(self.r,'scan',broken), self.assertRaises(TimeoutError):
            self.cycle()
        self.assertEqual(self.t.db.execute('select count(*) from tasks').fetchone()[0],0)
        self.cycle()
        self.run.assert_called_once()

    def test_persistence(self):
        with tempfile.TemporaryDirectory() as root:
            for _ in range(2):
                self.t=Twin(Path(root)/'test.sqlite','alex-ai',True,self.run)
                self.cycle()
                self.t.db.close()
        self.assertEqual(len(self.posts),1)

    def test_transport(self):
        r=Repo({'platform':'gitcode','repo':'a/b','allowed_ids':['7']})
        with patch.object(r.http,'open') as op:
            op.return_value.__enter__.return_value.read.return_value=b'{}'
            r.post(12,'hello')
            req=op.call_args.args[0]
            self.assertEqual(req.full_url,'https://api.gitcode.com/api/v5/repos/a/b/pulls/12/comments')
            self.assertEqual(req.headers['Authorization'],'Bearer secret2')
            self.assertEqual(json.loads(req.data),{'body':'hello'})

    def test_agent_environment(self):
        def fake(cmd, **kwargs):
            self.assertNotIn('GITHUB_TOKEN',kwargs['env'])
            self.assertNotIn('GITCODE_TOKEN',kwargs['env'])
            self.assertIn('read-only',cmd)
            Path(cmd[cmd.index('-o')+1]).write_text('{"score":101,"summary":"oops","findings":[]}')
            return Mock(returncode=0)
        with patch('agent.subprocess.run',fake),self.assertRaises(ValueError):
            agent.review({},'/usr/bin/true')

if __name__=='__main__':
    unittest.main()
