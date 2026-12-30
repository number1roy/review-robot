"""Validate review anchors against the pinned diff before proposing a write."""
import hashlib
import json
import re
from urllib.error import HTTPError

HEADER = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@')


def additions(diff):
    """Commit only complete unified hunks. No context, deletion or truncated anchors."""
    result = {}
    for hunk in re.split(r'(?m)(?=^@@ )',diff):
        lines = hunk.split('\n')
        header = HEADER.match(lines[0])
        if not header:
            continue
        _, old_count, start, new_count = header.groups()
        n = int(start)
        old = new = 0
        block = {}
        for row in lines[1:]:
            if not row or row.startswith('\\ No newline'):
                continue
            if row[0] not in '+- ':
                break
            if row[0]=='+':
                block[n] = row[1:].strip()
            if row[0]!='+':
                old += 1
            if row[0]!='-':
                new += 1
                n += 1
        else:
            if (old,new)==(int(old_count or 1),int(new_count or 1)):
                result.update(block)
    return result


def anchor(index, finding):
    lines = index.get(finding['path'],{})
    code = finding['code'].strip()
    if finding['side']!='new' or not code:
        return None
    if lines.get(finding['line'])==code:
        return finding['line']
    matches = [n for n,s in lines.items() if s==code]
    return matches[0] if len(matches)==1 else None


def semantic_anchor(index, finding, verdict):
    """Never move to an unrelated file or trust a guessed line number."""
    if finding.get("side") == "old":
        return "old"
    path = finding["path"]
    role = verdict.get("anchor_role")
    line = verdict.get("anchor_line")
    added = index.get(path, {})
    # A digest of test scripts cannot identify the binary under test. Prefer
    # the cited artifact selection in the same block, never an adjacent guess.
    issue = " ".join(finding.get(k, "") for k in ("title", "trigger", "impact"))
    if (role in {"omission", "cause", "condition"} and type(line) == int
            and verdict.get("anchor_reason", "").strip()
            and re.search(r"续测|断点|resume|checkpoint", issue, re.I)
            and re.search(r"构建|重编译|build|binary", issue, re.I)
            and re.search(r"glob\(['\"]\*\.py['\"]\)|hash_scripts\(", added.get(line, ""))):
        targets = {n for r in verdict.get("citations", []) for n in [r.get("line")]
                   if type(n) == int and abs(n-line) <= 12 and r.get("path") == path
                   and added.get(n) and r.get("code", "").strip() == added[n]
                   and re.search(r"\b(?:ASCEND_CUSTOM_OPP_PATH|OPP_PATH|plugin_path|binary_path)\b",
                                 added[n], re.I)}
        line = next(iter(targets)) if len(targets) == 1 else 0
        role = "condition"
        verdict["anchor_reason"] = ("已引用的构建产物路径决定加载位置，脚本摘要不能识别构建"
                                    if line else "缺少唯一的构建产物定位依据")
    if (role in {"cause", "condition", "omission", "effect"}
            and verdict.get("anchor_reason", "").strip() and type(line) == int
            and added.get(line) and any(
                r.get("path") == path and r.get("line") == line
                and r.get("code", "").strip() == added[line]
                for r in verdict.get("citations", []))):
        finding.update(side="new", line=line, code=added[line])
        return role
    finding.update(side="none", line=0, code="")
    return "overall"


def prepare(files, findings):
    index = {f['path']: additions(f['diff']) for f in files}
    texts, plan, seen = [], [], set()
    for f in findings:
        if isinstance(f,str):  # Legacy local fixtures only, never anchor free text.
            texts.append(f)
            continue
        path = f['path']
        line = anchor(index,f)
        where = path
        if line:
            where += f':{line}'
        elif f['side']=='old' and f['line']>0:
            where += f":{f['line']}（旧版）"
        title = f['title'].strip()
        issue = f"{f['severity']} · {title}"
        evidence = ' '.join(f['evidence'].split())
        fix = ' '.join(f['fix'].split())
        parts = [issue]
        if evidence and evidence.rstrip('。')!=title.rstrip('。'):
            parts.append(evidence)
        if fix:
            parts.append('建议：'+fix.removeprefix('建议：').removeprefix('建议'))
        body = '\n'.join(parts)
        # Structured findings have already been deduplicated and numbered.
        if "root" not in f:
            key = (path,line,title)
            if key in seen:
                continue
            seen.add(key)
        location = f'`{where}` · ' if where else ''
        texts.append(location+' '.join(parts))
        if line and title:
            plan.append(dict(index=len(texts),path=path,line=line,body=body.replace('@','＠'),
                             code=f['code'].strip(),title=title,severity=f['severity']))
    return texts,plan


def bind(memory, plan):
    old = memory.previous.get('anchors',{})
    current = memory.result
    active = {k:v for k,v in old.items() if k in current['open']}
    active.update(current.pop("matched_anchors",{}))
    send = []
    for item in plan:
        ident = current.get("ids",{}).get(str(item["index"]),f"R{current['round']}-{item['index']}")
        location = [item['path'],item['line'],item['code'],item['title']]
        if not current.get("roots") and any(k in old and (v==location or (v==location[:3] and item['title'] in current['open'][k]))
               for k,v in active.items()):
            continue
        active[ident]=location
        if ident in memory.reused:
            continue
        send.append(dict(item,issue=ident))
    current['anchors']=active
    return send


def marker(name,cid,item):
    digest=hashlib.sha256(f"{name}/{cid}/{item['issue']}".encode()).hexdigest()[:24]
    return f'<!-- review-twin-inline:{digest} -->'


def payload(name,cid,item):
    return (f"**{name} · {item['issue']}** · {item['body']}\n\n"+marker(name,cid,item))


def deliver(twin,repo,n,cid,head,base,plan,current=None,materials_current=None):
    """Persist each receipt. A retry reconciles uncertain writes before posting."""
    def save():
        with twin.db:
            twin.db.execute('UPDATE tasks SET inline_json=? WHERE repo=? AND task_id=?',
                            (json.dumps(plan,ensure_ascii=False),repo.key,cid))
    for item in plan:
        if item.get('state') in ('sent','fallback'):
            continue
        body = payload(twin.name,cid,item)
        if not twin.publish:
            print(f"[行内预览] {item['path']}:{item['line']}\n{body}",flush=True)
            continue
        if item.get('state')=='sending':
            tag = marker(twin.name,cid,item)
            found = next((c for c in repo.inline_comments(n) if tag in c['body']),None)
            if found:
                item.update(state='sent',receipt=str(found['id']))
                save()
                continue
        if current and not current():
            return None
        if repo.head(n)!=head or repo.snapshot.get('base')!=base:
            return False
        if materials_current and not materials_current():
            return False
        item['state']='sending'
        save()
        try:
            receipt=repo.post_inline(n,head,item['path'],item['line'],body)
            if not receipt.get('id'):
                raise ValueError('missing inline receipt')
            item.update(state='sent',receipt=str(receipt['id']))
        except HTTPError as exc:
            if exc.code not in (400,403,404,422) or (exc.headers and exc.headers.get('Retry-After')):
                raise
            item.update(state='fallback',error=exc.code)
        save()
    return True
