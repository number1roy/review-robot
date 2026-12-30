"""One durable review thread per database, repository and PR."""
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import inline
import adjudication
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
    last_input: int = 0
    receipts: dict = field(default_factory=dict)
    reused: dict = field(default_factory=dict)

    def load_receipts(self,db,repo,pr,head,base):
        # Partial fresh/incremental results never replace the active thread.
        if self.last_round <= self.previous.get("round",0):
            return
        rows=db.execute("""SELECT task_id,review_json,inline_json FROM tasks
            WHERE repo=? AND pr=? AND sha=? AND base IS ? AND status='done'
            AND cmd IN ('review fresh','incremental') AND baseline=0
            AND review_json IS NOT NULL AND inline_json IS NOT NULL""",(repo,pr,head,base))
        for task,raw,plan in rows:
            prior=json.loads(raw)
            if prior.get("round",0)<=self.previous.get("round",0):
                continue
            for item in json.loads(plan):
                key=item["issue"]
                sig=prior.get("signatures",{}).get(key)
                if sig and item.get("state")=="sent" and key in prior.get("ids",{}).values():
                    identity=(sig["evidence"],sig["line"])
                    self.receipts[identity]=None if identity in self.receipts else (key,[task,head])

    @classmethod
    def load(cls, db, path, repo, pr, fresh=False):
        row = db.execute("""SELECT session_id,review_json,task_id FROM tasks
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
        last_input=0
        if row and not fresh:
            metric=db.execute("SELECT data FROM telemetry WHERE repo=? AND task_id=?", (repo,row[2])).fetchone()
            if metric:
                stages=json.loads(metric[0]).get('stages',{})
                last_input=sum(stages.get(name,{}).get('input_tokens',0)
                               for name in ('review','supplement','incremental'))
        return cls(directory,previous,thread_id(row[0]) if row and not fresh else '',fresh=fresh,last_input=last_input,
                   last_round=json.loads(last[0]).get('round',0) if last else 0)

    def record(self, data, answer, score, weights, partial):
        previous = self.previous
        old = previous.get('open',{})
        checks = {}
        for check in answer['followup']:
            key = check['id']
            if key not in old or key in checks or check['status'] not in ('fixed','partially_fixed','open','unknown','false_positive','obsolete','regressed'):
                raise ValueError('invalid issue reference')
            checks[key] = check
        cycle = max(previous.get('round',0),self.last_round)+1
        active = {}
        archive=dict(previous.get('archive',{}))
        roots=dict(previous.get('roots',{}))
        roots.update(answer.get('aliases',{}))
        signatures=dict(previous.get("signatures",{}))
        for key,(sig,_) in answer.get("matched",{}).items():
            signatures[key]=sig
        ids={}
        labels={'partially_fixed':'部分修复','fixed':'已修复','open':'仍存在','unknown':'待核实','obsolete':'已失效',
                'false_positive':'已撤销（原检视误报）','regressed':'再次出现'}
        lines = []
        verified = {}
        updated = {}
        current_risks = {}
        reassessed = answer.get("reassessed", {})
        if reassessed:
            texts, _ = inline.prepare(data["files"], list(reassessed.values()))
            updated = dict(zip(reassessed, texts))
        for key, issue in old.items():
            if self.fresh and key not in checks:
                active[key] = issue
                continue
            check = checks.get(key, {})
            status = check.get("status", "unknown")
            proof = check.get("evidence", "").strip()
            if not proof:
                status = "unknown"
            verified[key] = dict(status=status, evidence=proof)
            if status in ("open", "unknown", "regressed", "partially_fixed"):
                active[key] = updated.get(key, issue) if status == "open" else issue
            else:
                archive[key] = dict(status=status, issue=issue)
            reason = " ".join(proof.split())[:140] if proof else "本轮没有独立确认该项"
            if key in updated and status == "open":
                current_risks[key] = adjudication.risk(reassessed[key])
                before = previous.get("risks", {}).get(key)
                if before and before[0] != current_risks[key][0]:
                    verified[key]["severity_change"] = [
                        before[0],
                        current_risks[key][0],
                    ]
                    reason = f"{before[0]} → {current_risks[key][0]} · {reason}"
            initial = check.get("initial")
            if initial and status == "unknown" and initial["status"] in labels:
                verified[key]["initial"] = initial
                detail = " ".join(initial["evidence"].split())[:120]
                reason = f"{reason}，主检视初判{labels[initial['status']]}（{detail}）"
            lines.append(f"{key} {labels[status]} · {reason}")
        for i,text in enumerate(answer['findings'],1):
            prefix='T' if self.ephemeral else 'R'
            key=answer.get('regressions',{}).get(str(i),f'{prefix}{cycle}-{i}')
            ids[str(i)]=key
            sig=answer.get("signatures",{}).get(str(i))
            receipt=self.receipts.get((sig["evidence"],sig["line"])) if sig else None
            if receipt and key not in archive and receipt[0] not in archive and receipt[0] not in active:
                key,origin=receipt
                self.reused[key]=origin
                ids[str(i)]=key
                lines.append(f"{key} 已有同版本行内意见")
            if key in archive:
                archive.pop(key)
                verified[key]=dict(status='regressed',evidence=text)
                lines.append(f'{key} 再次出现')
            root=answer.get('roots',{}).get(str(i))
            if root:
                roots[root]=key
            if str(i) in answer.get("signatures",{}):
                signatures[key]=answer["signatures"][str(i)]
            active[key]=text
        self.result = dict(round=cycle, head=data['head'], base=data.get('snapshot',{}).get('base'),
                           score=score, weights=weights, roots=roots, archive=archive, ids=ids,
                           partial=bool(partial),mode=data.get('command'), open=active, checks=verified, rebuilt=self.rebuilt)
        if current_risks:
            self.result["risks"]=current_risks
        first = dict(previous.get("first_seen", {}))
        for key in ids.values():
            first[key] = data["head"]
        if previous.get("manual"):
            self.result["manual"] = previous["manual"]
        self.result["first_seen"] = first
        categories = dict(previous.get("categories", {}))
        categories.update({ids[i]: name for i,name in answer.get("categories", {}).items() if i in ids})
        categories.update({k:f["category"] for k,f in reassessed.items() if "category" in f})
        self.result["categories"] = {k:v for k,v in categories.items() if k in active}
        self.result["signatures"]=signatures
        self.result["matched_anchors"]={k:a for k,(_,a) in answer.get("matched",{}).items()}
        if self.fresh or previous.get('work_id'):
            self.result['work_id']=self.directory.name
        if self.fresh:
            # A blind review cannot silently dispose of unseen historical issues.
            self.result['untouched']=[k for k in old if k not in verified]
        prior = None if self.fresh else previous.get('score')
        if score is not None and prior is not None and weights==previous.get('weights'):
            lines.insert(0,f'{prior} → {score}（{score-prior:+d} 分）')
        return '**历史问题复核**\n'+'\n'.join('- '+x for x in lines) if lines else ''
