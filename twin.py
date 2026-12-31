import argparse
import events
import efficiency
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
import sync_review
import rules
import adjudication
import review_memory
import inline
import delta
import reports
import subprocess
from platforms import Repo


VERSION = adjudication.VERSION


def material_fields(meta):
    return {
        k: meta.get(k)
        for k in ("title", "description_hash", "body", "base_ref", "head_ref")
    }


def legacy_materials(repo, meta, related, opts, stored):
    """Validate a queued post2/post3 or post4 delivery against its original inputs."""
    fields = material_fields(meta)
    required = [
        {k: v for k, v in r.items() if k != "updated"}
        for r in related
        if r.get("required", True)
    ]
    if stored == digest(["post4", fields, required, opts]):
        return True
    # Older deployments classified a whole line together, including trial merges.
    if related:
        lines = (meta.get("title", "") + "\n" + meta.get("body", "")).splitlines()
        old = set(
            context.references(
                repo,
                dict(
                    body="\n".join(
                        line for line in lines if context.DEPENDENCY.search(line)
                    )
                ),
            )
        )
        by_ref = {(r["kind"], r["number"]): r for r in related}
        # GitHub's issues endpoint also returns pull requests.
        if repo.github:
            for kind, number in old:
                if kind == "issues" and ("pulls", number) in by_ref:
                    by_ref.setdefault((kind, number), by_ref["pulls", number])
        if not old.issubset(by_ref):
            return False
        old_keys = {(by_ref[k]["kind"], by_ref[k]["number"]) for k in old}
        if any((r["kind"], r["number"]) not in old_keys for r in required):
            return False
        required = [
            dict(
                {
                    k: v
                    for k, v in by_ref[key].items()
                    if k not in ("role", "updated", "failure")
                },
                required=True,
            )
            for key in context.references(repo, meta)
            if key in old
        ]
    return stored == digest([fields, required, opts])


class Twin:
    def __init__(self, path, name, publish=False, run=agent.review, settings=None, config=None):
        self.opts = options(config)
        if not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', name):
            raise ValueError('分身名称只能含字母、数字、下划线和短横线')
        self.name, self.publish, self.run = name, publish, run
        self.path = path
        self.settings = settings or Settings()
        self.db = sqlite3.connect(path,timeout=15)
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
                             ('baseline','INTEGER'),('artifact','TEXT'),('artifact_kind','TEXT'),('fingerprint','TEXT'),('materials','TEXT'),('review_policy','TEXT')]:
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

    def worker_copy(self):
        worker = copy.copy(self)
        worker.db = sqlite3.connect(self.path,timeout=15)
        return worker

    def poll(self,repo):
        events.poll(self,repo)

    def materials(self,repo,cmd,meta):
        related=context.lookup(repo,meta,self.opts) if cmd not in ('help','summary') else []
        required=[{k:v for k,v in r.items() if k not in ('updated','role','required','failure')}
                  for r in related if r.get('required',True)]
        return digest([material_fields(meta),required]),related

    def generate(self,repo,n,cmd,head,meta,related):
        kind='summary' if cmd=='summary' else 'score'
        meta=dict(meta)
        if cmd not in ('help','summary') and self.opts['fetch_full_files']:
            context.common_base(repo,n,meta,head)
        meta.update(related_hash=digest(related),policy_hash=digest(self.opts))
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
        if isinstance(repo,Repo):
            repo.limits=(self.opts['module_chars'],self.opts['max_modules'] if cmd!='summary' else 1)
        files,skipped=repo.changes(n)
        stats=agent.usage.get()
        if stats is not None:
            stats["effective_mode"]=cmd
        if stats is not None and not since and cmd!='summary':
            stats.update(manifest=getattr(repo,'manifest',[]),skipped=skipped,
                         diff_chars=sum(len(f['diff']) for f in files),coverage='D')
        integration = None
        if not since and cmd != "summary" and isinstance(repo, Repo) and (cmd == "score" or str(self.path) != ":memory:"):
            integration = sync_review.detect(self.path,repo,n,meta,head,skipped)
        if not files and not since and not integration:
            return (prefix+'未获取到可读差异，未评分。请检查文件大小和类型。'),None,False,None,None,None
        data=dict(command=cmd,repository=repo.key,pr=n,head=head,snapshot=meta,files=files,skipped=skipped)
        if skipped and not since:
            reasons={}
            for row in getattr(repo,'manifest',[]):
                if row.get('reason'):
                    reason=row['reason']
                    reasons[reason]=reasons.get(reason,0)+row.get('count',1)
            data['_skip_reasons']=reasons
        if cmd=='summary':
            text=self.run(data)
            return text,None,False,kind,fp,text
        memory=None
        if cmd=='score':
            last = self.db.execute('''SELECT review_json FROM tasks WHERE repo=? AND pr=?
                AND status='done' AND review_json IS NOT NULL AND (cmd NOT IN ('review fresh','incremental') OR baseline=1) ORDER BY completed DESC,rowid DESC LIMIT 1''',
                (repo.key,n)).fetchone()
            memory=review_memory.Memory(Path('.'),json.loads(last[0]) if last else {},ephemeral=True)
        elif str(self.path)!=':memory:' or cmd=='incremental':
            memory=review_memory.Memory.load(self.db,self.path,repo.key,n,cmd=='review fresh')
            memory.load_receipts(self.db,repo.key,n,head,meta.get('base'))
        if since:
            data.update(since=since,files=changes,full_files=files,skipped=0)
        if memory:
            memory.opts=self.opts
        old=memory.previous if memory and not memory.fresh else {}
        if integration:
            old = sync_review.attach(data,integration,self.db,memory,fp,self.opts)
            files,skipped = data["files"],0
            if stats is not None:
                stats.update(skipped=0, diff_chars=sum(len(f["diff"]) for f in files))
        contract=reports.fingerprint(kind,'',meta)
        if not integration and cmd=='recheck' and self.opts['focused_recheck'] and not skipped and meta.get('base'):
            focus=efficiency.focus(old,files,contract)
            if focus:
                data.update(files=focus,focused=True)
                prefix=f'聚焦复检覆盖 {len(focus)}/{len(files)} 个文件，未重评整个 PR。'
        if self.opts['cache_context'] and cmd!='review fresh' and hasattr(repo,'__dict__'):
            data['_cache']=vars(repo).get('evidence_cache')
            data['_fingerprint']=fp
        data['context']=context.collect(repo,data,self.opts,old,related)
        if isinstance(repo, Repo) and self.opts["investigation"] and str(self.path)!=":memory:" and not integration:
            import evidence_tools
            data["_tools"] = evidence_tools.Store.for_task(self.path, repo, data)
        token=review_memory.current.set(memory)
        try:
            import archive_review
            archive_review.start(data, memory)
            text=self.run(data)
            archive_review.finish(text, data)
            if integration:
                sync_review.restore_history(integration,memory)
            stats=agent.usage.get()
            if stats is not None:
                stats.update(data.get('_quality',{}))
        finally:
            review_memory.current.reset(token)
        audit=memory.audit if memory and not data.get('focused') else None
        if memory and memory.result and not since and not skipped and not memory.result.get('partial'):
            memory.result.update(diff_hashes=efficiency.hashes(files),contract=contract)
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
        previous = self.db.execute('SELECT base,materials,review_policy FROM tasks WHERE repo=? AND task_id=?', key).fetchone()
        if sha and previous and previous[0] and previous[0] != base:
            return 'stale'
        logging.info('%s #%s head=%s base=%s CI=%s mergeable=%s',repo.key,n,head,base,meta.get('ci'),meta.get('mergeable'))
        if not events.current(self,repo,n,cid,cmd):
            return 'superseded'
        marker = f'<!-- review-twin:{self.name}:{cid} -->'
        duplicate = bool(answer and '<!-- v6-duplicate -->' in answer)
        if answer and self.publish:
            if any(marker in row['body'] for row in repo.comments(n)):
                return 'duplicate' if duplicate else 'done'
        if sha and head != sha:
            return 'stale'
        materials,related=self.materials(repo,cmd,meta)
        policy=digest([VERSION,agent.REVIEW_ID,rules.LOCK["commit"],self.opts])
        legacy = bool(answer and previous and previous[2] is None)

        def matches(snapshot, current, refs):
            if legacy:
                return legacy_materials(repo, snapshot, refs, self.opts, previous[1])
            return previous is not None and previous[1] == current

        def materials_current():
            snapshot = getattr(repo, "snapshot", {})
            current, refs = self.materials(repo, cmd, snapshot)
            return current == materials and (
                not legacy or matches(snapshot, current, refs)
            )

        if answer and not matches(meta, materials, related):
            return 'stale'
        if not answer and cmd == 'review' and self.settings.deduplicate_commit:
            prior = self.db.execute("""SELECT 1 FROM tasks WHERE repo=? AND pr=? AND sha=?
                AND status='done' AND cmd IN ('review','recheck','review fresh')
                AND (baseline=1 OR (baseline IS NULL AND cmd!='review fresh' AND review_json IS NOT NULL))
                AND base IS ? AND materials=? AND review_policy=? AND answer NOT LIKE '%未获取到可读差异%' LIMIT 1""",
                (repo.key,n,head,base,materials,policy)).fetchone()
            if prior and not sync_review.resume_pending(self.db, repo.key, n, head, base, materials, policy):
                if not self.opts['reply_duplicate']:
                    return 'duplicate'
                duplicate=True
                answer=(f'当前版本 `{head[:10]}` 已检视。复核历史问题请发 `@{self.name} recheck`，'
                        f'从头检视请发 `@{self.name} review fresh`。\n\n<!-- v6-duplicate -->'+marker)
                with self.db:
                    self.db.execute('UPDATE tasks SET answer=?,materials=?,review_policy=? WHERE repo=? AND task_id=?',(answer,materials,policy,*key))
        plan = []
        if answer:
            row = self.db.execute('SELECT inline_json FROM tasks WHERE repo=? AND task_id=?',key).fetchone()
            plan = json.loads(row[0] or '[]')
        if not answer:
            memory = None
            with self.db:
                self.db.execute('UPDATE tasks SET sha=?,base=?,materials=?,review_policy=? WHERE repo=? AND task_id=?', (head, base, materials,policy, *key))
            import archive_review
            with archive_review.capture(self.path, cid, self.opts):
                text,memory,advance,kind,fp,artifact=self.generate(repo,n,cmd,head,meta,related)
            agent.remaining(1)
            footer = f'{self.name} · `{head[:10]}`'
            answer = f'{text}\n\n{footer}\n\n{marker}'
            with self.db:
                sid = memory.sid if memory and memory.result else None
                plan = memory.inline_plan if memory else []
                if sid:
                    origins={k:v for k,v in memory.previous.get("origins",{}).items()
                             if k in memory.result["open"]}
                    origins.update(memory.reused)
                    origins.update({item["issue"]:[cid,head] for item in plan})
                    memory.result["origins"]=origins
                    if artifact:
                        artifact["origins"]=origins
                record = json.dumps(memory.result,ensure_ascii=False) if sid else None
                self.db.execute("""UPDATE tasks SET answer=?,session_id=?,review_json=?,inline_json=?,
                                baseline=?,artifact_kind=?,fingerprint=?,artifact=? WHERE repo=? AND task_id=?""",
                                (answer,sid,record,json.dumps(plan,ensure_ascii=False),int(advance),kind,fp,
                                 json.dumps(artifact,ensure_ascii=False) if artifact else None,*key))
        if not events.current(self,repo,n,cid,cmd):
            return 'superseded'
        if repo.head(n) != head or getattr(repo, 'snapshot', {}).get('base') != base:
            return 'stale'
        if not materials_current():
            # No writes yet on the first delivery. Rebuild once from the new description.
            if not any(item.get('state') in ('sending','sent') for item in plan):
                with self.db:
                    changed=self.db.execute('''UPDATE tasks SET answer=NULL,inline_json=NULL,
                        review_json=NULL,session_id=NULL,artifact=NULL,artifact_kind=NULL,
                        fingerprint=NULL,baseline=NULL,materials=NULL
                        WHERE repo=? AND task_id=? AND attempts=0''',key)
                if changed.rowcount:
                    return 'pending'
            return 'stale'
        if plan:
            delivered = inline.deliver(self,repo,n,cid,head,base,plan,
                                       lambda: events.current(self,repo,n,cid,cmd),materials_current)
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
                if repo.head(n)!=head or repo.snapshot.get('base')!=base or not materials_current():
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
        stats=dict(version=VERSION,requested_mode=cmd,calls=0,max_model_calls=self.opts['max_model_calls'],token_budget=self.opts['token_budget'])
        meter=agent.usage.set(stats)
        ready, error = 0, None
        token = agent.deadline.set(time.monotonic()+self.settings.task_timeout)
        try:
            if repo.allowed != {'*'} and author not in repo.allowed:
                status = 'unauthorized'
            else:
                status = self.perform(repo, cid, n, cmd, sha, answer)
        except Exception as exc:
            status = 'failed' if attempts >= self.settings.max_retries or isinstance(exc,efficiency.BudgetExceeded) else 'pending'
            wait = backoff(exc,self.settings.retry_delay,attempts)
            ready = time.time()+wait
            error = label(exc)
            with self.db:
                throttle(self.db,repo,exc,wait)
            logging.warning('%s #%s %s %s',repo.key,n,error,status)
        finally:
            stats['over_token_budget']=stats.get('input_tokens',0)+stats.get('output_tokens',0)>stats['token_budget']
            stats['elapsed_ms']=round((time.monotonic()-started)*1000)
            agent.deadline.reset(token)
            agent.usage.reset(meter)
        with self.db:
            if stats['calls'] or 'candidates' in stats or 'coverage' in stats:
                self.db.execute('INSERT OR REPLACE INTO telemetry VALUES(?,?,?)',
                                (repo.key,cid,json.dumps(stats,ensure_ascii=False)))
            self.db.execute("""UPDATE tasks SET status=?, attempts=attempts+1, ready=?,error=?,completed=?
                               WHERE repo=? AND task_id=?""",(status,ready,error,time.time() if status=='done' else None,repo.key,cid))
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
    rules.install()
    options = config.get('scheduler',{}).copy()
    options.setdefault('poll_interval',config.get('interval',60))
    settings = Settings(**options)
    repos = [Repo(r) for r in config['repositories']]
    if not repos:
        parser.error('请配置至少一个仓库')
    cli = agent.executable(config.get('codex', 'auto'))
    lock = open(str(state) + '.lock', 'a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    twin = Twin(state, config['name'], args.publish, lambda data: agent.review(data, cli), settings, config)
    logging.info('%s %s workers=%s skill=%s source=%s', mode, state,settings.max_workers,agent.REVIEW_ID,rules.LOCK['commit'])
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
