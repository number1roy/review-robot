import argparse
import events
from providers.router import Router
from providers import recovery
from providers.deepseek import PermanentError
from migration import state as ledger
import efficiency
import recheck
import snapshots
import context
from verification.evidence import digest
from events import command as command
from options import options
import copy
import signal
from threading import Event
from scheduler import Settings, backoff, label, serve, throttle
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.error import HTTPError

import agent
import review_memory
import inline
import delta
import reports
import subprocess
from platforms import Repo


class Twin:
    def __init__(self, path, name, publish=False, run=agent.review, settings=None, config=None):
        self.opts = options(config)
        self.capture = snapshots.Capture(path,config or {})
        self.router=Router(config or {})
        self.router.check_publish(publish)
        if not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', name):
            raise ValueError('分身名称只能含字母、数字、下划线和短横线')
        self.name, self.publish, self.run = name, publish, run
        self.path = path
        self.settings = settings or Settings()
        self.db = sqlite3.connect(path,timeout=15)
        version=self.db.execute('PRAGMA user_version').fetchone()[0]
        exists=self.db.execute("SELECT 1 FROM sqlite_master WHERE name='tasks'").fetchone()
        if version==ledger.VERSION:
            required={'review_heads','review_revisions','agent_bindings','migration_log','tasks'}
            if not required<={r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}:
                self.db.close()
                raise RuntimeError('incomplete database migration')
        if version not in (0,ledger.VERSION) or (exists and version!=ledger.VERSION):
            self.db.close()
            raise RuntimeError("旧库必须先通过 python3 -m migration.prepare 迁移到副本")
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS scans(repo TEXT PRIMARY KEY, start TEXT, since TEXT, cursors TEXT);
          CREATE TABLE IF NOT EXISTS tasks(
            repo TEXT, cid TEXT, pr INTEGER, cmd TEXT, sha TEXT, answer TEXT,
            attempts INTEGER DEFAULT 0, status TEXT DEFAULT 'pending', PRIMARY KEY(repo,cid));
        """)

        columns = {row[1] for row in self.db.execute('PRAGMA table_info(tasks)')}
        for column, kind in [('author','TEXT'), ('base','TEXT'), ('error','TEXT'),
                             ('ready','REAL DEFAULT 0'), ('started','REAL'), ('session_id','TEXT'),
                             ('review_json','TEXT'), ('completed','REAL'), ('inline_json','TEXT'),
                             ('baseline','INTEGER'),('artifact','TEXT'),('artifact_kind','TEXT'),('fingerprint','TEXT')]:
            if column not in columns:
                self.db.execute(f'ALTER TABLE tasks ADD COLUMN {column} {kind}')
        events.migrate(self.db)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS cooldown(scope TEXT PRIMARY KEY, until REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS task_queue ON tasks(status,ready);
            CREATE INDEX IF NOT EXISTS task_pr ON tasks(repo,pr,status,sha);
            CREATE INDEX IF NOT EXISTS history_pr ON tasks(repo,pr,completed DESC);
            CREATE VIEW IF NOT EXISTS pr_sessions AS
                SELECT t.repo,t.pr,t.session_id,t.sha,t.completed FROM tasks t
                WHERE t.rowid=(SELECT rowid FROM tasks WHERE repo=t.repo AND pr=t.pr
                    AND status='done' AND session_id IS NOT NULL AND (cmd NOT IN ('review fresh','incremental') OR baseline=1)
                    ORDER BY completed DESC,rowid DESC LIMIT 1);
            CREATE UNIQUE INDEX IF NOT EXISTS active_pr ON tasks(repo,pr) WHERE status='running';
        """)

        ledger.initialize(self.db)
        recovery.initialize(self.db)

    def worker_copy(self):
        worker = copy.copy(self)
        worker.db = sqlite3.connect(self.path,timeout=15)
        return worker

    def poll(self,repo):
        events.poll(self,repo)

    def generate(self,repo,n,cmd,head,meta):
        kind='summary' if cmd=='summary' else 'score'
        meta=dict(meta)
        if cmd not in ('help','summary') and self.opts['fetch_full_files']:
            context.common_base(repo,n,meta,head)
        related=context.lookup(repo,meta,self.opts) if cmd not in ('help','summary') else []
        primary=self.router.select(repo.key,cmd)[2] if cmd!='help' else None
        meta.update(related_hash=digest(related),policy_hash=digest(self.opts),
                    plan_hash=digest([self.router.fingerprint,primary]))
        fp=reports.fingerprint(kind,head,meta)
        if cmd=='help':
            return reports.help_text(self.name),None,False,None,None,None
        if cmd in ('summary','score'):
            cached=reports.cached(self.db,repo.key,n,kind,fp)
            if cached:
                text=cached if kind=='summary' else reports.score(self.db,repo.key,n,cached,fp)
                return text,None,False,None,None,None

        prefix=''
        since=None
        if cmd=='incremental':
            baseline=delta.baseline(self.db,repo.key,n)
            if not baseline:
                prefix='没有检视基线，本轮执行完整检视。'
            elif not baseline[1] or baseline[1]!=meta.get('base'):
                prefix='目标分支基线变化或不可核实，本轮执行完整检视。'
            elif baseline[0]==head:
                return '暂无新增修改。',None,False,None,None,None
            else:
                try:
                    changes=delta.fetch(self.path,repo,n,baseline[0],head)
                    if not changes:
                        return '两个版本之间没有净变化。',None,True,None,None,None
                    since=baseline[0]
                except (delta.Unavailable,UnicodeError,OSError,subprocess.TimeoutExpired) as exc:
                    logging.warning('incremental fallback %s',type(exc).__name__)
                    prefix='无法可靠比较两个版本，本轮执行完整检视。'
            if prefix:
                cmd='review'
                meta['plan_hash']=digest([self.router.fingerprint,self.router.select(repo.key,cmd)[2]])
                fp=reports.fingerprint(kind,head,meta)
        if isinstance(repo,Repo):
            repo.limits=(self.opts['module_chars'],self.opts['max_modules'] if cmd!='summary' else 1)
        files,skipped=repo.changes(n)
        stats=agent.usage.get()
        if stats is not None:
            stats["effective_mode"]=cmd
        if stats is not None and not since and cmd!='summary':
            stats.update(manifest=getattr(repo,'manifest',[]),skipped=skipped,
                         diff_chars=sum(len(f['diff']) for f in files),coverage='D')
        if not files and not since:
            return (prefix+'未获取到可读差异，未评分。请检查文件大小和类型。'),None,False,None,None,None
        data=dict(command=cmd,repository=repo.key,pr=n,head=head,snapshot=meta,files=files,skipped=skipped)
        if cmd=='summary':
            text=self.router.run(data,self.run)
            return text,None,False,kind,fp,text
        memory=None
        if cmd=='score':
            last = self.db.execute('''SELECT review_json FROM tasks WHERE repo=? AND pr=?
                AND status='done' AND review_json IS NOT NULL AND (cmd NOT IN ('review fresh','incremental') OR baseline=1) ORDER BY completed DESC,rowid DESC LIMIT 1''',
                (repo.key,n)).fetchone()
            memory=review_memory.Memory(Path('.'),json.loads(last[0]) if last else {},ephemeral=True)
        elif str(self.path)!=':memory:' or cmd=='incremental':
            _,provider,key=self.router.select(repo.key,cmd)
            legacy=provider['type']=='codex_cli' and not provider.get('account')
            memory=review_memory.Memory.load(self.db,self.path,repo.key,n,cmd=='review fresh',
                key,legacy,provider.get('model','codex'))
            memory.load_receipts(self.db,repo.key,n,head,meta.get('base'))
        if since:
            data.update(since=since,files=changes,full_files=files,skipped=0)
        if memory:
            memory.opts=self.opts
        old=memory.previous if memory and not memory.fresh else {}
        contract=reports.fingerprint(kind,'',meta)
        if cmd=='recheck' and old:
            data['recheck_scope']=recheck.scope(old,head,meta.get('base'),files,skipped)
            if data['recheck_scope']['mode']=='unknown':
                prefix='上轮差异无法可靠比较，已扩大复检范围。'
        # Keep all PR paths visible on a new revision for cross-file effects.
        if self.opts['focused_recheck'] and data.get('recheck_scope',{}).get('mode')=='same':
            focus=efficiency.focus(old,files,contract)
            if focus:
                data.update(files=focus,focused=True)
                prefix=f'聚焦复检覆盖 {len(focus)}/{len(files)} 个文件，未重评整个 PR。'
        if self.opts['cache_context'] and cmd!='review fresh' and hasattr(repo,'__dict__'):
            data['_cache']=vars(repo).get('evidence_cache')
            data['_fingerprint']=fp
        data['context']=context.collect(repo,data,self.opts,old,related)
        if self.capture.selected(data):
            try:
                snapshots.save(self.capture.directory,snapshots.freeze(data,memory))
            except Exception as exc:
                logging.warning("shadow capture failed: %s",type(exc).__name__)
        token=review_memory.current.set(memory)
        try:
            text=self.router.run(data,self.run)
            stats=agent.usage.get()
            if stats is not None:
                stats.update(data.get('_quality',{}))
        finally:
            review_memory.current.reset(token)
        audit=memory.audit if memory and not data.get('focused') else None
        if memory and memory.result and not since and not skipped and cmd!='score':
            memory.result['line_snapshot']=recheck.snapshot(files)
            memory.result['file_snapshot']=efficiency.hashes(files)
            if not memory.result.get('partial') or data.get('focused'):
                memory.result.update(diff_hashes=memory.result['file_snapshot'],contract=contract)
            if data.get('recheck_scope'):
                memory.result['comparison']=data['recheck_scope']['mode']
        if cmd=='score':
            if not audit:
                raise ValueError('missing score record')
            return reports.score(self.db,repo.key,n,audit,fp),None,False,kind,fp,audit
        if prefix:
            text+='\n\n'+prefix
        advance=not data['skipped'] and not (memory and memory.result.get('incomplete_delta'))
        if memory and memory.result.get('partial'):
            advance=False
        if cmd=='review fresh' and not advance:
            text+='\n\n本轮覆盖不完整，保留原有效会话和基线。'
        return text,memory,advance,kind if audit else None,fp if audit else None,audit or None

    def perform(self, repo, cid, n, cmd, sha, answer):
        key = (repo.key, cid)
        try:
            head = repo.head(n)
        except HTTPError as exc:
            if repo.github and exc.code == 404:  # ordinary issue
                return 'ignored'
            raise
        if not head:
            return 'closed'
        meta = getattr(repo, 'snapshot', {})
        base = meta.get('base')
        previous = self.db.execute('SELECT base,review_json FROM tasks WHERE repo=? AND task_id=?', key).fetchone()
        if answer and previous and previous[1]:
            stored=json.loads(previous[1])
            if 'parent_rev' in stored and stored['parent_rev']!=ledger.head(self.db,repo.key,n)[0]:
                return 'stale'
        if sha and previous and previous[0] and previous[0] != base:
            return 'stale'
        logging.info('%s #%s head=%s base=%s CI=%s mergeable=%s',repo.key,n,head,base,meta.get('ci'),meta.get('mergeable'))
        if not events.current(self,repo,n,cid,cmd):
            return 'superseded'
        marker = f'<!-- review-twin:{self.name}:{cid} -->'
        duplicate = bool(answer and '<!-- v6-duplicate -->' in answer)
        if sha and head != sha:
            return 'stale'
        if answer and self.publish:
            if any(marker in row['body'] for row in repo.comments(n)):
                return 'duplicate' if duplicate else 'done'
        if not answer and cmd == 'review' and self.settings.deduplicate_commit:
            prior = self.db.execute("""SELECT 1 FROM tasks WHERE repo=? AND pr=? AND sha=?
                AND status='done' AND cmd IN ('review','recheck','review fresh')
                AND (baseline=1 OR (baseline IS NULL AND cmd!='review fresh' AND review_json IS NOT NULL))
                AND base IS ? AND answer NOT LIKE '%未获取到可读差异%' LIMIT 1""",
                (repo.key,n,head,base)).fetchone()
            if prior:
                if not self.opts['reply_duplicate']:
                    return 'duplicate'
                duplicate=True
                answer=(f'当前版本 `{head[:10]}` 已检视。复核历史问题请发 `@{self.name} recheck`，'
                        f'从头检视请发 `@{self.name} review fresh`。\n\n<!-- v6-duplicate -->'+marker)
                with self.db:
                    self.db.execute('UPDATE tasks SET answer=? WHERE repo=? AND task_id=?',(answer,*key))
        plan = []
        if answer:
            row = self.db.execute('SELECT inline_json FROM tasks WHERE repo=? AND task_id=?',key).fetchone()
            plan = json.loads(row[0] or '[]')
        if not answer:
            memory = None
            with self.db:
                self.db.execute('UPDATE tasks SET sha=?,base=? WHERE repo=? AND task_id=?', (head, base, *key))
            text,memory,advance,kind,fp,artifact=self.generate(repo,n,cmd,head,meta)
            agent.remaining(1)
            if memory and memory.result:
                if ledger.head(self.db,repo.key,n)[0]!=memory.parent_rev:
                    return 'stale'
                if memory.sid and self.db.execute('SELECT 1 FROM tasks WHERE session_id=? AND (repo!=? OR pr!=?)',
                                                  (memory.sid,repo.key,n)).fetchone():
                    raise PermanentError('session does not belong to this PR')
            footer = f'{self.name} · `{head[:10]}`'
            answer = f'{text}\n\n{footer}\n\n{marker}'
            with self.db:
                sid = memory.sid if memory and memory.result and memory.sid else None
                plan = memory.inline_plan if memory else []
                if memory and memory.result:
                    memory.result.update(provider_key=memory.provider_key,model=memory.model,parent_rev=memory.parent_rev)
                    origins={k:v for k,v in memory.previous.get("origins",{}).items()
                             if k in memory.result["open"]}
                    origins.update(memory.reused)
                    origins.update({item["issue"]:[cid,head] for item in plan})
                    memory.result["origins"]=origins
                    if artifact:
                        artifact["origins"]=origins
                record = json.dumps(memory.result,ensure_ascii=False) if memory and memory.result else None
                self.db.execute("""UPDATE tasks SET answer=?,session_id=?,review_json=?,inline_json=?,
                                baseline=?,artifact_kind=?,fingerprint=?,artifact=? WHERE repo=? AND task_id=?""",
                                (answer,sid,record,json.dumps(plan,ensure_ascii=False),int(advance),kind,fp,
                                 json.dumps(artifact,ensure_ascii=False) if artifact else None,*key))
        if not events.current(self,repo,n,cid,cmd):
            return 'superseded'
        if repo.head(n) != head or getattr(repo, 'snapshot', {}).get('base') != base:
            return 'stale'
        if plan:
            delivered = inline.deliver(self,repo,n,cid,head,base,plan,
                                       lambda: events.current(self,repo,n,cid,cmd))
            if delivered is None:
                return 'superseded'
            if not delivered:
                return 'stale'
            if self.publish:
                fallback=[x for x in plan if x.get('state')=='fallback']
                if fallback:
                    info='\n'.join(f"- {x['issue']} · `{x['path']}:{x['line']}` · "+x['body'].replace('\n',' ')
                                   for x in fallback).replace('@','＠')
                    if info not in answer:
                        content,separator,tail=answer.rpartition('\n\n'+self.name+' · `')
                        if not separator:
                            content,separator,tail=answer.rpartition(marker)
                        answer=content.rstrip()+'\n\n**未能行内发布**\n'+info+'\n\n'+separator.lstrip()+tail
                        with self.db:
                            self.db.execute('UPDATE tasks SET answer=? WHERE repo=? AND task_id=?',(answer,*key))
        if self.publish:
            if plan:
                if not events.current(self,repo,n,cid,cmd):
                    return 'superseded'
                if repo.head(n)!=head or repo.snapshot.get('base')!=base:
                    return 'stale'
            repo.post(n, answer)
        else:
            print(f'[预览] {repo.key} #{n}\n{answer}', flush=True)
        return 'duplicate' if duplicate else 'done'

    def claim(self, clients):
        names = ','.join('?' for _ in clients)
        now = time.time()
        # Idle workers do not contend for SQLite's single writer slot.
        if not self.db.execute("SELECT 1 FROM tasks WHERE status='pending' AND ready<=? LIMIT 1",
                               (now,)).fetchone():
            return None
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            row = self.db.execute(f"""
                SELECT repo,task_id,pr,cmd,sha,answer,attempts,author FROM tasks AS t
                WHERE status='pending' AND ready<=? AND repo IN ({names})
                AND NOT EXISTS (SELECT 1 FROM cooldown WHERE scope IN ('*',t.repo) AND until>?)
                AND NOT EXISTS (SELECT 1 FROM tasks AS other WHERE other.repo=t.repo
                    AND other.pr=t.pr AND (other.status='running' OR
                         (other.status='pending' AND other.rowid<t.rowid
                          AND other.cmd!='help' AND t.cmd!='help')))
                ORDER BY t.rowid LIMIT 1""", (now,*clients,now)).fetchone()
            if row:
                self.db.execute("""UPDATE tasks SET status='running',started=?,error=NULL
                                   WHERE repo=? AND task_id=?""",(now,*row[:2]))
        return row

    def execute(self, repo, cid, n, cmd, sha, answer, attempts, author):
        started=time.monotonic()
        stats=dict(version='6.8.0-dev',requested_mode=cmd,calls=0,max_model_calls=self.opts['max_model_calls'],token_budget=self.opts['token_budget'])
        if attempts and self.router.semaphores and not answer:
            recovery.restore_usage(self.db,repo.key,cid,stats)
        scope=recovery.task.set((self.db,repo.key,cid,self.router.fingerprint))
        meter=agent.usage.set(stats)
        ready, error = 0, None
        token = agent.deadline.set(time.monotonic()+self.settings.task_timeout)
        try:
            if repo.allowed != {'*'} and author not in repo.allowed:
                status = 'unauthorized'
            else:
                status = self.perform(repo, cid, n, cmd, sha, answer)
        except Exception as exc:
            status = 'failed' if attempts >= self.settings.max_retries or isinstance(exc,(efficiency.BudgetExceeded,PermanentError)) else 'pending'
            wait = backoff(exc,self.settings.retry_delay,attempts)
            ready = time.time()+wait
            if isinstance(exc,recovery.Cooling):
                ready=max(ready,exc.until)
            error = label(exc)
            with self.db:
                throttle(self.db,repo,exc,wait)
            logging.warning('%s #%s %s %s',repo.key,n,error,status)
        finally:
            stats['over_token_budget']=stats.get('input_tokens',0)+stats.get('output_tokens',0)>stats['token_budget']
            stats['elapsed_ms']=stats.pop('prior_ms',0)+round((time.monotonic()-started)*1000)
            agent.deadline.reset(token)
            agent.usage.reset(meter)
            recovery.task.reset(scope)
        with self.db:
            if status!='pending' or error in ('ValueError','KeyError','TypeError'):
                self.db.execute("DELETE FROM remote_steps WHERE repo=? AND task=?",(repo.key,cid))
            if stats['calls'] or 'candidates' in stats or 'coverage' in stats:
                self.db.execute('INSERT OR REPLACE INTO telemetry VALUES(?,?,?)',
                                (repo.key,cid,json.dumps(stats,ensure_ascii=False)))
            self.db.execute("""UPDATE tasks SET status=?, attempts=attempts+1, ready=?,error=?,completed=?
                               WHERE repo=? AND task_id=?""",(status,ready,error,time.time() if status=='done' else None,repo.key,cid))
            if status=='done':
                ledger.record(self.db,repo.key,cid)
        logging.info('%s #%s comment=%s %s',repo.key,n,cid,status)

    def drain(self, repo):
        # Synchronous path for the isolated demo and unit fixtures.
        while True:
            task = self.claim([repo.key])
            if not task:
                break
            self.execute(repo,*task[1:])


def show_status(state):
    if not state.exists():
        print('尚无任务记录', state)
        return
    db = sqlite3.connect(state.as_uri()+'?mode=ro',uri=True)
    try:
        print('状态统计',dict(db.execute('SELECT status,count(*) FROM tasks GROUP BY status')))
        db.row_factory = sqlite3.Row
        for row in db.execute("""SELECT * FROM tasks ORDER BY status IN ('pending','running') DESC,
                                  rowid DESC LIMIT 100"""):
            item = dict(row)
            ready = item.get('ready') or 0
            delay = max(0,int(ready-time.time())) if item['status']=='pending' else 0
            print(item['repo'], '#'+str(item['pr']), item['cmd'], item['status'],
                  '已尝试',item['attempts'],item.get('error') or '',f'等待 {delay}s' if delay else '')
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default='config.json')
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--publish', action='store_true')
    parser.add_argument('--status', action='store_true')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    os.umask(0o077)
    path = Path(args.config).resolve()
    config = json.loads(path.read_text())
    mode = 'live' if args.publish else 'preview'
    state = path.with_suffix('.' + mode + '.sqlite')
    if args.status:
        return show_status(state)
    options = config.get('scheduler',{}).copy()
    options.setdefault('poll_interval',config.get('interval',60))
    settings = Settings(**options)
    repos = [Repo(r) for r in config['repositories']]
    if not repos:
        parser.error('请配置至少一个仓库')
    plan=Router(config)
    plan.check_publish(args.publish)
    plan.check(config['repositories'])
    cli=agent.executable(plan.cli) if plan.cli else 'auto'
    lock = open(str(state) + '.lock', 'a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    twin = Twin(state, config['name'], args.publish, lambda data: agent.review(data, cli), settings, config)
    logging.info('%s %s workers=%s', mode, state,settings.max_workers)
    stop = Event()
    signal.signal(signal.SIGTERM,lambda *_: stop.set())
    signal.signal(signal.SIGINT,lambda *_: stop.set())
    try:
        return serve(twin,repos,args.once,stop)
    finally:
        twin.db.close()
        lock.close()


if __name__ == '__main__':
    raise SystemExit(main())
