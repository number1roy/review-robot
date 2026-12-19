import copy
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, Event, Barrier
import time
import unittest
from urllib.error import HTTPError
from unittest.mock import Mock, patch

import agent
from scheduler import Settings, serve
from twin import Twin


class Fake:
    key = 'gitcode:Ascend/MindIE-SD'
    github = False
    allowed = {'7'}

    def __init__(self):
        self.requests = []
        self.posts = []
        self.version = 'old'
        self.scans = 0

    def worker_copy(self):
        return copy.copy(self)

    def scan(self,since,cursors):
        self.scans += 1
        for cid,(n,cmd) in enumerate(self.requests):
            yield n, dict(id=str(cid),body='@bot '+cmd, user={'id':7},
                          created_at='2099-01-01T00:00:00Z',_head='old',_base='base')

    def head(self,n):
        self.snapshot = {'base':'base','title':str(n)}
        return self.version

    def changes(self,n):
        return [{'path':'x','diff':'+x'}],0

    def post(self,n,answer):
        self.posts.append(n)

    def comments(self,n):
        return []


class Pool(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo=Fake()
        self.t=Twin(Path(tmp.name)/'test.sqlite','bot',True,Mock(return_value='ok'))
        self.addCleanup(self.t.db.close)

    def counts(self):
        return dict(self.t.db.execute('SELECT status,count(*) FROM tasks GROUP BY status'))

    def test_twenty(self):
        self.repo.requests=[(n,'review') for n in range(1,21)]
        gate=Barrier(4,timeout=5)
        active=set()
        peaks=[]
        lock=Lock()
        def run(data):
            n=data['pr']
            self.assertEqual(data['snapshot']['title'],str(n))
            with lock:
                self.assertNotIn(n,active)
                active.add(n)
                peaks.append(len(active))
            gate.wait()
            time.sleep(.015)
            with lock:
                active.remove(n)
            return 'reviewed'
        self.t.run=run
        self.assertEqual(serve(self.t,[self.repo],True),0)
        self.assertEqual(max(peaks),4)
        self.assertEqual(self.counts(),{'done':20})
        self.assertEqual(sorted(self.repo.posts),list(range(1,21)))

    def test_scan_during_work(self):
        self.t.settings=Settings(poll_interval=1)
        stop=Event()
        seen=Event()
        self.repo.requests=[(1,'review')]
        def run(data):
            if data['pr']==1:
                self.repo.requests.append((2,'review'))
                seen.wait(5)
                stop.set()
            else:
                seen.set()
            return 'ok'
        self.t.run=run
        serve(self.t,[self.repo],stop=stop)
        self.assertTrue(seen.is_set())
        self.assertGreaterEqual(self.repo.scans,2)
        self.assertEqual(self.counts(),{'done':2})

    def test_mutex_and_force(self):
        self.repo.requests=[(1,'review'),(1,'review'),(1,'recheck'),(2,'review')]
        active=set()
        lock=Lock()
        def run(data):
            n=data['pr']
            with lock:
                self.assertNotIn(n,active)
                active.add(n)
            time.sleep(.04)
            with lock:
                active.remove(n)
            return 'ok'
        self.t.run=run
        serve(self.t,[self.repo],True)
        self.assertEqual(self.counts(),{'done':3,'duplicate':1})
        self.assertEqual(sorted(self.repo.posts),[1,1,2])

    def test_stale_in_queue(self):
        self.repo.requests=[(1,'review')]
        self.t.poll(self.repo)
        self.repo.version='new'
        serve(self.t,[self.repo],True)
        self.assertEqual(self.counts(),{'stale':1})
        self.t.run.assert_not_called()

    def test_recover(self):
        self.repo.requests=[(1,'review')]
        self.t.poll(self.repo)
        self.t.claim([self.repo.key])
        self.assertEqual(self.counts(),{'running':1})
        self.t.db.close()
        self.t=Twin(self.t.path,'bot',True,Mock(return_value='ok'))
        self.addCleanup(self.t.db.close)
        serve(self.t,[self.repo],True)
        self.assertEqual(self.counts(),{'done':1})

    def test_throttle(self):
        self.t.settings=Settings(max_workers=1)
        self.repo.requests=[(1,'review'),(2,'review')]
        self.t.run.side_effect=HTTPError('',429,'',{'Retry-After':'125'},None)
        serve(self.t,[self.repo],True)
        self.assertEqual(self.counts(),{'pending':2})
        self.t.run.assert_called_once()
        until=self.t.db.execute('SELECT until FROM cooldown').fetchone()[0]
        self.assertGreater(until,time.time()+120)

    def test_model_limit(self):
        self.repo.requests=[(1,'review')]
        self.t.run.side_effect=agent.RateLimited()
        serve(self.t,[self.repo],True)
        self.assertEqual(self.t.db.execute('SELECT scope FROM cooldown').fetchone()[0],'*')
        self.assertIsNone(self.t.claim([self.repo.key]))

    def test_timeout(self):
        self.repo.requests=[(1,'review')]
        self.t.settings=Settings(task_timeout=1,max_retries=0)
        self.t.run.side_effect=lambda data: time.sleep(1.02) or 'late'
        serve(self.t,[self.repo],True)
        self.assertEqual(self.counts(),{'failed':1})
        self.assertEqual(self.t.db.execute('SELECT error FROM tasks').fetchone()[0],'TimeoutError')
        self.assertEqual(self.repo.posts,[])

    def test_cli_processes(self):
        import json
        import sys
        # Substitute a standalone executable for Codex. Exercise real subprocess
        # boundaries, output file isolation, and two-stage routing without network.
        cli = self.t.path.parent / 'fake-codex'
        cli.write_text('#!' + sys.executable + '\n' + r'''
import sys,json,os,time
from pathlib import Path
root=Path(__file__).parent
out=Path(sys.argv[sys.argv.index('-o')+1])
prompt=sys.stdin.read()
if sys.argv[sys.argv.index('--output-schema')+1].endswith('route.json'):
    result=dict(operators=[],topics=[],uncertain=False)
else:
    pr=json.loads(prompt.rsplit('\n',1)[1])['pr']['pr']
    start=time.time()
    if pr <= 4:
        (root / ('ready'+str(pr))).touch()
        while len(list(root.glob('ready*'))) < 4:
            if time.time()-start>8: sys.exit(2)
            time.sleep(.01)
    time.sleep(.03)
    import uuid
    print(json.dumps(dict(type='thread.started',thread_id=str(uuid.uuid4()))))
    result=dict(followup=[],gap='result-'+str(pr),findings=[],partial=True,
                ratings=[dict(value='3',evidence='ok')]*5)
    (root / ('record'+str(pr))).write_text(json.dumps([start,time.time(),os.getpid(),str(out)]))
out.write_text(json.dumps(result))
''')
        cli.chmod(0o700)
        self.repo.requests=[(n,'review') for n in range(1,21)]
        self.t.run=lambda data:agent.review(data,str(cli))
        self.assertEqual(serve(self.t,[self.repo],True),0)
        records=[json.loads(f.read_text()) for f in cli.parent.glob('record*')]
        self.assertEqual(len(records),20)
        self.assertEqual(len({r[3] for r in records}),20)
        peak=max(sum(a<=r[0]<b for a,b,_,_ in records) for r in records)
        self.assertEqual(peak,4)
        for n,answer in self.t.db.execute('SELECT pr,answer FROM tasks'):
            self.assertIn('result-'+str(n)+'\n',answer)
