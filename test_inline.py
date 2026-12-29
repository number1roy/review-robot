from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock,patch
from urllib.error import HTTPError
import agent
import inline
from platforms import Repo
from test_scheduler import Fake
from test_skills import answer
from twin import Twin

DIFF='@@ -2,2 +2,3 @@\n context\n-old\n+bad()\n+more()\n@@ -20 +21 @@\n-other\n+last()\n'


def issue(**kw):
    return dict(dict(path='kernel.py',line=3,side='new',code='bad()',severity='P1',
                     title='wrong call',evidence='bad input',fix='change call'),**kw)


class Anchors(TestCase):
    def test_hunks(self):
        self.assertEqual(inline.additions(DIFF),{3:'bad()',4:'more()',21:'last()'})
        self.assertEqual(inline.additions('@@ -0,0 +1,2 @@\n+truncated'),{})
        self.assertEqual(inline.additions('@@ -1 +0,0 @@\n-old'),{})

    def test_invalid_or_ambiguous(self):
        files=[dict(path='kernel.py',diff=DIFF.replace('more()','bad()'))]
        for f in [issue(line=5),issue(side='old'),issue(path='wrong'),issue(code='context',line=2)]:
            text,plan=inline.prepare(files,[f])
            self.assertTrue(text)
            self.assertFalse(plan)

    def test_relocate_unique(self):
        text,plan=inline.prepare([dict(path='kernel.py',diff=DIFF)],[issue(line=88),issue()])
        self.assertEqual(len(text),1)
        self.assertEqual(plan[0]['line'],3)

    def test_api(self):
        for github in (True,False):
            r=object.__new__(Repo)
            r.github=github
            r.api=Mock()
            r.post_inline(42,'abc','kernel.py',3,'text')
            data={'path':'kernel.py','body':'text'}
            data.update(dict(line=3,side='RIGHT',commit_id='abc') if github
                        else dict(position=3,position_type='text'))
            r.api.assert_called_once_with('/pulls/42/comments',body=data)


class Delivery(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo=Fake()
        self.repo.requests=[(1,'review')]
        self.repo.changes=lambda n:([dict(path='kernel.py',diff=DIFF)],0)
        self.repo.post=Mock()
        self.repo.post_inline=Mock(return_value={'id':1})
        self.repo.inline_comments=Mock(return_value=[])
        self.reply=answer()
        self.reply.update(findings=[issue()],recommendation='建议修改后复检',coverage={'正确性':'存在问题'},followup=[])
        def invoke(prompt,path,schema):
            if schema=='route.json':
                return dict(operators=[],uncertain=False,topics=[])
            if schema=='verify.json':
                return dict(checks=self.reply['followup'])
            agent.review_memory.current.get().sid='00000000-0000-0000-0000-000000000001'
            return self.reply
        self.run=Mock(side_effect=agent.review)
        self.t=Twin(Path(tmp.name)/'test.sqlite','bot',True,self.run)
        self.addCleanup(self.t.db.close)
        stub=patch('agent.invoke',invoke)
        stub.start()
        self.addCleanup(stub.stop)

    def cycle(self):
        self.t.poll(self.repo)
        self.t.drain(self.repo)
        return self.t.db.execute('SELECT status FROM tasks ORDER BY rowid DESC LIMIT 1').fetchone()[0]

    def retry(self):
        with self.t.db:
            self.t.db.execute('UPDATE tasks SET ready=0')
        self.assertEqual(self.cycle(),'done')
        self.run.assert_called_once()

    def test_report(self):
        self.assertEqual(self.cycle(),'done')
        self.assertEqual(self.repo.post_inline.call_args.args[:4],(1,'old','kernel.py',3))
        self.assertIn('建议：change call',self.repo.post_inline.call_args.args[4])
        report=self.repo.post.call_args.args[1]
        self.assertTrue(report.startswith('| 五维评分 |'))
        self.assertIn('建议暂缓合入',report)  # P1 overrides the proposed verdict.
        self.assertNotIn('建议修改后复检',report)
        for field in ('检视覆盖','wrong call','kernel.py:3','bad input','change call','imreview','Direct','已读','扣分原因'):
            self.assertNotIn(field,report)

    def test_both_types(self):
        self.reply['findings'].append(issue(title='跨 PR 契约冲突',side='none',path='',line=0,code=''))
        self.reply['ratings'][1]=dict(value='2',evidence='输入约束不完整')
        self.reply['ratings'][2]=dict(value='1',evidence='缺少边界测试')
        self.reply['ratings'][3]=dict(value='NA',evidence='not applicable')
        self.assertEqual(self.cycle(),'done')
        self.repo.post_inline.assert_called_once()
        report=self.repo.post.call_args.args[1]
        self.assertLess(report.index('综合'),report.index('扣分原因'))
        self.assertLess(report.index('缺少边界测试'),report.index('跨 PR 契约冲突'))
        self.assertEqual(report.count('输入约束不完整'),1)
        for field in ('wrong call','not applicable','已核实'):
            self.assertNotIn(field,report)

    def test_partial_fallback(self):
        self.reply['findings'].append(issue(title='second issue',line=4,code='more()'))
        self.repo.post_inline.side_effect=[{'id':11},HTTPError('',422,'',{},None)]
        self.repo.post.side_effect=[TimeoutError(),{}]
        self.cycle()
        self.retry()
        report=self.repo.post.call_args.args[1]
        self.assertNotIn('wrong call',report)
        self.assertEqual(report.count('second issue'),1)
        self.assertIn('kernel.py:4',report)

    def test_same_line_distinct(self):
        self.cycle()
        self.reply.update(findings=[issue(title='independent issue')],followup=[dict(id='R1-1',status='open',evidence='line 3')])
        self.repo.requests.append((1,'recheck'))
        self.assertEqual(self.cycle(),'done')
        self.assertEqual(self.repo.post_inline.call_count,2)
        self.assertNotIn('wrong call',self.repo.post.call_args.args[1])

    def test_preview(self):
        self.t.publish=False
        with patch('builtins.print') as printer:
            self.assertEqual(self.cycle(),'done')
            self.assertIn('行内预览',printer.call_args_list[0].args[0])
        self.repo.post_inline.assert_not_called()
        self.repo.post.assert_not_called()

    def test_recheck(self):
        self.cycle()
        self.repo.requests.append((1,'recheck'))
        self.reply.update(findings=[],followup=[dict(id='R1-1',status='open',evidence='line 3')])
        self.assertEqual(self.cycle(),'done')
        self.repo.post_inline.assert_called_once()
        self.assertEqual(self.repo.post.call_count,2)
        self.assertIn('仍存在',self.repo.post.call_args.args[1])

    def test_fallback(self):
        self.repo.post_inline.side_effect=HTTPError('',422,'',{},None)
        self.assertEqual(self.cycle(),'done')
        self.assertIn('kernel.py:3',self.repo.post.call_args.args[1])
        self.assertIn('wrong call',self.repo.post.call_args.args[1])

    def test_lost_receipt(self):
        def lost(n,h,p,l,body):
            self.repo.inline_comments.return_value=[dict(id=12,body=body)]
            raise TimeoutError
        self.repo.post_inline.side_effect=lost
        self.assertEqual(self.cycle(),'pending')
        self.retry()
        self.repo.post_inline.assert_called_once()
        self.repo.post.assert_called_once()

    def test_failed_summary(self):
        self.repo.post.side_effect=[TimeoutError(),{}]
        self.assertEqual(self.cycle(),'pending')
        self.retry()
        self.repo.post_inline.assert_called_once()

    def test_partial_post(self):
        self.reply['findings'].append(issue(title='other',line=4,code='more()'))
        self.repo.post_inline.side_effect=[{'id':1},TimeoutError(),{'id':2}]
        self.assertEqual(self.cycle(),'pending')
        self.retry()
        self.assertEqual([c.args[3] for c in self.repo.post_inline.call_args_list],[3,4,4])

    def test_description_changes_between_inline_writes(self):
        self.reply['findings'].append(issue(title='other',line=4,code='more()'))
        def moved(*args):
            def head(n):
                self.repo.snapshot=dict(base='base',title=str(n),body='new evidence')
                return 'old'
            self.repo.head=head
            return {'id':1}
        self.repo.post_inline.side_effect=moved
        self.assertEqual(self.cycle(),'stale')
        self.repo.post_inline.assert_called_once()
        self.repo.post.assert_not_called()

    def test_new_head(self):
        def moved(*args):
            self.repo.version='new'
            return {'id':1}
        self.repo.post_inline.side_effect=moved
        self.assertEqual(self.cycle(),'stale')
        self.repo.post.assert_not_called()
