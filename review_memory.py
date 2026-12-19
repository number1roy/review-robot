"""One durable review thread per database, repository and PR."""
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
from uuid import UUID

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

    @classmethod
    def load(cls, db, path, repo, pr):
        row = db.execute("""SELECT session_id,review_json FROM tasks
            WHERE repo=? AND pr=? AND status='done' AND review_json IS NOT NULL
            ORDER BY completed DESC,rowid DESC LIMIT 1""", (repo,pr)).fetchone()
        root = Path(str(path)+'.work').resolve()
        directory = root / hashlib.sha256(repo.encode()).hexdigest()[:20] / str(int(pr))
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.resolve() != directory:
            raise ValueError('unexpected worktree symlink')
        return cls(directory, json.loads(row[1]), thread_id(row[0])) if row else cls(directory, {})

    def record(self, data, answer, score, weights, partial):
        previous = self.previous
        old = previous.get('open',{})
        checks = {}
        for check in answer['followup']:
            key = check['id']
            if key not in old or key in checks or check['status'] not in ('fixed','open','unknown'):
                raise ValueError('invalid issue reference')
            checks[key] = check
        cycle = previous.get('round',0)+1
        active = {}
        lines = []
        verified = {}
        for key, issue in old.items():
            check = checks.get(key,{})
            status = check.get('status','unknown')
            proof = check.get('evidence','').strip()
            if not proof or (partial and status=='fixed'):
                status='unknown'
            verified[key] = dict(status=status, evidence=proof)
            if status!='fixed':
                active[key]=issue
            label={'fixed':'已修复','open':'仍存在','unknown':'待核实'}[status]
            lines.append(f'{key} {label}')
        for i,text in enumerate(answer['findings'],1):
            active[f'R{cycle}-{i}']=text
        self.result = dict(round=cycle, head=data['head'], base=data.get('snapshot',{}).get('base'),
                           score=score, weights=weights, open=active, checks=verified, rebuilt=self.rebuilt)
        prior = previous.get('score')
        if score is not None and prior is not None and weights==previous.get('weights'):
            lines.insert(0,f'{prior} → {score}（{score-prior:+d} 分）')
        return '复检：'+' · '.join(lines) if lines else ''
