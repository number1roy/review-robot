"""One durable review thread per database, repository and PR."""
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
from uuid import UUID,uuid4

current = ContextVar('review_memory', default=None)


def thread_id(raw):
    # Never let a malformed identifier turn into a CLI option or thread-name lookup.
    return str(UUID(raw))


@dataclass
class Memory:
    directory: Path
    previous: dict
    sid: str = ''
    result: dict = field(default_factory=dict)
    rebuilt: bool = False
    ephemeral: bool = False
    audit: dict = field(default_factory=dict)
    inline_plan: list = field(default_factory=list)

    opts: dict = field(default_factory=dict)
    fresh: bool = False
    last_round: int = 0

    @classmethod
    def load(cls, db, path, repo, pr, fresh=False):
        row = db.execute("""SELECT session_id,review_json FROM tasks
            WHERE repo=? AND pr=? AND status='done' AND review_json IS NOT NULL AND (cmd NOT IN ('review fresh','incremental') OR baseline=1)
            ORDER BY completed DESC,rowid DESC LIMIT 1""", (repo,pr)).fetchone()
        root = Path(str(path)+'.work').resolve()
        directory = root / hashlib.sha256(repo.encode()).hexdigest()[:20] / str(int(pr))
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.resolve() != directory:
            raise ValueError('unexpected worktree symlink')
        previous=json.loads(row[1]) if row else {}
        if fresh:
            directory=directory/str(uuid4())
            directory.mkdir(mode=0o700)
        elif previous.get('work_id'):
            directory=directory/thread_id(previous['work_id'])
            directory.mkdir(mode=0o700,exist_ok=True)
            if directory.resolve()!=directory:
                raise ValueError('session symlink')
        last=db.execute("""SELECT review_json FROM tasks WHERE repo=? AND pr=? AND status='done'
            AND review_json IS NOT NULL ORDER BY completed DESC,rowid DESC LIMIT 1""",(repo,pr)).fetchone()
        return cls(directory,previous,thread_id(row[0]) if row and not fresh else '',fresh=fresh,
                   last_round=json.loads(last[0]).get('round',0) if last else 0)

    def record(self, data, answer, score, weights, partial):
        previous = self.previous
        old = previous.get('open',{})
        checks = {}
        for check in answer['followup']:
            key = check['id']
            if key not in old or key in checks or check['status'] not in ('fixed','open','unknown','false_positive','obsolete','regressed'):
                raise ValueError('invalid issue reference')
            checks[key] = check
        cycle = max(previous.get('round',0),self.last_round)+1
        active = {}
        archive=dict(previous.get('archive',{}))
        roots=dict(previous.get('roots',{}))
        ids={}
        labels={'fixed':'已修复','open':'仍存在','unknown':'待核实','obsolete':'已失效',
                'false_positive':'已撤销（原检视误报）','regressed':'再次出现'}
        lines = []
        verified = {}
        for key, issue in old.items():
            check = checks.get(key,{})
            status = check.get('status','unknown')
            proof = check.get('evidence','').strip()
            if not proof:
                status='unknown'
            verified[key] = dict(status=status, evidence=proof)
            if status in ('open','unknown','regressed'):
                active[key]=issue
            else:
                archive[key]=dict(status=status,issue=issue)
            reason=' '.join(proof.split())[:140] if proof else '本轮没有独立确认该项'
            lines.append(f'{key} {labels[status]} · {reason}')
        for i,text in enumerate(answer['findings'],1):
            prefix='T' if self.ephemeral else 'R'
            key=answer.get('regressions',{}).get(str(i),f'{prefix}{cycle}-{i}')
            ids[str(i)]=key
            if key in archive:
                archive.pop(key)
                verified[key]=dict(status='regressed',evidence=text)
                lines.append(f'{key} 再次出现')
            root=answer.get('roots',{}).get(str(i))
            if root:
                roots[root]=key
            active[key]=text
        self.result = dict(round=cycle, head=data['head'], base=data.get('snapshot',{}).get('base'),
                           score=score, weights=weights, roots=roots, archive=archive, ids=ids,
                           partial=bool(partial),mode=data.get('command'), open=active, checks=verified, rebuilt=self.rebuilt)
        if self.fresh or previous.get('work_id'):
            self.result['work_id']=self.directory.name
        if self.fresh:
            # A blind review cannot silently dispose of unseen historical issues.
            self.result['untouched']=[k for k in old if verified[k]['status']=='unknown']
        prior = None if self.fresh else previous.get('score')
        if score is not None and prior is not None and weights==previous.get('weights'):
            lines.insert(0,f'{prior} → {score}（{score-prior:+d} 分）')
        return '**历史问题复核**\n'+'\n'.join('- '+x for x in lines) if lines else ''
