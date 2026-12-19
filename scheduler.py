"""SQLite is the queue. Only the long-lived workers enter the executor."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Event
import logging
import time
from urllib.error import HTTPError

import agent


@dataclass(frozen=True)
class Settings:
    max_workers: int = 4
    poll_interval: int = 60
    task_timeout: int = 1200
    max_retries: int = 3
    retry_delay: int = 60
    same_pr_concurrency: int = 1
    deduplicate_commit: bool = True

    def __post_init__(self):
        for key, value in vars(self).items():
            if key == 'deduplicate_commit':
                if type(value) is not bool:
                    raise ValueError(key)
            elif type(value) is not int or value < (0 if key == 'max_retries' else 1):
                raise ValueError(key)
        if self.same_pr_concurrency != 1:
            raise ValueError('同一 PR 仅支持串行执行')


def label(exc):
    return 'HTTP %s' % exc.code if isinstance(exc, HTTPError) else type(exc).__name__


def backoff(exc, delay, attempt):
    wait = delay * 2**min(attempt, 6)
    if isinstance(exc, HTTPError) and exc.headers:
        hint = exc.headers.get('Retry-After','')
        if hint.isdigit():
            wait = max(wait, int(hint))
    return wait


def throttle(db, repo, exc, wait):
    if isinstance(exc, agent.RateLimited):
        scope = '*'
    elif isinstance(exc, HTTPError) and exc.code == 429:
        scope = repo.key
    else:
        return
    db.execute('''INSERT INTO cooldown VALUES(?,?) ON CONFLICT(scope)
                  DO UPDATE SET until=max(until,excluded.until)''', (scope,time.time()+wait))


def consume(twin, repos, stop, once):
    worker = twin.worker_copy()
    try:
        clients = {repo.key:repo.worker_copy() for repo in repos}
        while not stop.is_set():
            task = worker.claim(clients)
            if task:
                worker.execute(clients[task[0]], *task[1:])
            elif once:
                break
            else:
                stop.wait(0.5)
    finally:
        worker.db.close()


def serve(twin, repos, once=False, stop=None):
    stop = stop or Event()
    cfg = twin.settings
    # Caller holds the exclusive state-file lock. No other workers can still own a task.
    with twin.db:
        twin.db.execute("UPDATE tasks SET status='pending' WHERE status='running'")
    failures = {}
    due = {}
    workers = []
    with ThreadPoolExecutor(max_workers=cfg.max_workers, thread_name_prefix='review') as pool:
        try:
            while not stop.is_set():
                for future in workers:
                    if future.done():
                        future.result()
                for repo in repos:
                    if stop.is_set() or due.get(repo.key,0) > time.time():
                        continue
                    if twin.db.execute('SELECT 1 FROM cooldown WHERE scope=? AND until>?',
                                       (repo.key,time.time())).fetchone():
                        failures[repo.key] = 1
                        continue
                    try:
                        twin.poll(repo)
                        failures.pop(repo.key,None)
                        logging.info('%s 扫描成功', repo.key)
                        due[repo.key] = time.time()+cfg.poll_interval
                    except Exception as exc:
                        attempt = failures.get(repo.key,0)
                        failures[repo.key] = attempt+1
                        wait = backoff(exc,cfg.retry_delay,attempt)
                        due[repo.key] = time.time()+wait
                        with twin.db:
                            throttle(twin.db,repo,exc,wait)
                        logging.warning('%s 扫描失败 %s，%ss 后重试',repo.key,label(exc),wait)
                if not workers:
                    workers = [pool.submit(consume,twin,repos,stop,once) for _ in range(cfg.max_workers)]
                if once:
                    for future in workers:
                        future.result()
                    break
                stop.wait(0.5)
        finally:
            stop.set()
    pending = twin.db.execute("SELECT 1 FROM tasks WHERE status IN ('pending','failed','running')").fetchone()
    return int(bool(failures or pending))
