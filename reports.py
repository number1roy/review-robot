"""Render reports and cache only artifacts belonging to successful tasks."""
import claim_evidence
import hashlib
import json
import re
from pathlib import Path
from rules import REVIEW, skill_folder

ROOT=Path(__file__).resolve().parent


def help_text(name):
    commands=[('', '完整检视、行内意见和评分'),('review','同默认检视'),('review fresh','从头完整检视，不继承历史会话'),
              ('recheck','强制完整复检，跟踪历史问题'),('summary','总结修改内容和影响'),
              ('incremental','只检视上次成功检视后的净变化，无可靠基线时完整检视'),
              ('score','查看详细得分及扣分依据，不发表行内意见'),('help','查看帮助')]
    return '| 指令 | 功能 |\n|---|---|\n'+'\n'.join(
        f"| `@{name}{' '+cmd if cmd else ''}` | {desc} |" for cmd,desc in commands) + "\n\n请优先新发主评论。编辑仅在启用回看且未超出窗口时可能触发，同一评论的相同命令不会重复执行。"


def fingerprint(kind,head,meta):
    fields=['base','title','body','base_ref','head_ref','description_hash']
    if kind=='score':
        fields.extend(['ci','mergeable','related_hash','policy_hash','merge_base'])
    digest=hashlib.sha256(json.dumps([kind,head,{k:meta.get(k) for k in fields}],
                                      sort_keys=True).encode())
    paths=[ROOT/'agent.py',ROOT/'reports.py',ROOT/'platforms.py',ROOT/'claim_evidence.py',ROOT/'claim.json',ROOT/'claim_proof.json',ROOT/'evidence_batch.json',ROOT/'planning.py',ROOT/'module.json',ROOT/'efficiency.py']
    if kind=='summary':
        paths.extend([ROOT/'summary.json',ROOT/'skills/pr-summary/SKILL.md'])
    else:
        paths.extend([ROOT/'investigation.py',ROOT/'investigate.json',ROOT/'evidence_tools.py',ROOT/'contract_review.py',ROOT/'sync_review.py',ROOT/'revisions.py',ROOT/'source_budget.py',ROOT/'adjudication.py',ROOT/'quality_gate.py',ROOT/'citations.py',ROOT/'citation_repair.json',ROOT/'context.py',ROOT/'review_context.py',ROOT/'api-references.json',ROOT/'verify.json',ROOT/'review_memory.py'])
        paths.extend(sorted((ROOT/'verification').rglob('*.py')))
        paths.extend(sorted((ROOT/'skills').rglob('*.md')))
        paths.extend([ROOT/'schema.json',ROOT/'inline.py',ROOT/'route.json'])
        for skill in (REVIEW,'ascend-op-review'):
            d=skill_folder(skill)
            for file in sorted(d.rglob('*.md')):
                digest.update(str(file.relative_to(d)).encode()+file.read_bytes())
    for p in paths:
        digest.update(p.read_bytes())
    return digest.hexdigest()


def cached(db,key,n,kind,fp):
    # A newer state-changing review supersedes older scores even without its own artifact.
    row=db.execute("""SELECT artifact,fingerprint,artifact_kind FROM tasks
        WHERE repo=? AND pr=? AND status='done'
        AND (cmd NOT IN ('review fresh','incremental') OR baseline=1)
        AND (artifact_kind=? OR (?='score' AND review_json IS NOT NULL))
        AND (?='score' OR fingerprint=?)
        ORDER BY completed DESC,rowid DESC LIMIT 1""",(key,n,kind,kind,kind,fp)).fetchone()
    if not row or not row[0] or row[1:] != (fp,kind):
        return None
    artifact = json.loads(row[0])
    # Keep incomplete reports for audit, but allow the next command to recover.
    if kind == 'score' and not artifact.get('manual') and (artifact.get('points') is None or
                            any(r['value']=='unknown' for r in artifact['rows'])):
        return None
    return artifact


def summary(data,invoke,path):
    if 'snapshot' in data:
        meta=data['snapshot']
        data=dict(data,snapshot=dict(meta,**claim_evidence.describe(meta.get('body',''),65536)))
    rules=(ROOT/'skills/pr-summary/SKILL.md').read_text()
    result=invoke(rules+'\n'+json.dumps(data,ensure_ascii=False),path,'summary.json')
    changes='\n'.join('- '+s for s in result['changes'][:6])
    text=f"**修改目的**\n\n{result['purpose']}\n\n**主要修改**\n\n{changes}\n\n**影响范围**\n\n{result['impact']}"
    if data.get('skipped'):
        text+=f"\n\n未覆盖 {data['skipped']} 个文件。"
    if data.get('snapshot',{}).get('body_truncated'):
        text+='\n\nPR 描述过长，仅概述已读取的章节。'
    return text.replace('@','＠')


def audit(dimensions,ratings,memory,points,gaps,standalone):
    issues=memory.result['open']
    rows=[]
    used=set()
    for (label,weight),rating in zip(dimensions,ratings):
        refs=[]
        if rating['value'] not in ('3','NA'):
            for key in rating.get('refs',[]):
                if re.fullmatch('N[1-9][0-9]*',key):
                    key=memory.result.get("ids",{}).get(key[1:],f"R{memory.result['round']}-{key[1:]}")
                if key in issues and key not in used:
                    refs.append(key)
                    used.add(key)
        rows.append(dict(label=label,weight=weight,value=rating['value'],refs=refs,
                         details=rating.get('details') or [rating['evidence']],
                         evidence=rating['evidence'], anchors={k:memory.result.get("anchors", {}).get(k, [])[:2]
                                                               for k in refs}))
    return dict(rows=rows,points=points,gaps=gaps,issues=issues,
                origins=memory.previous.get("origins",{}),
                prefix=f"T{memory.result['round']}-" if standalone else '')


def receipts(db,key,n):
    found={}
    for task,sha,raw in db.execute("""SELECT task_id,sha,inline_json FROM tasks WHERE repo=? AND pr=?
             AND status='done' AND inline_json IS NOT NULL ORDER BY completed""",(key,n)):
        for item in json.loads(raw):
            if item.get('state')=='sent':
                found[(task,sha,item['issue'])]=item
    return found


def score(db,key,n,report,fp):
    links=receipts(db,key,n)
    rows=report['rows']
    weight=sum(r['weight'] for r in rows if r['value']!='NA')
    table=['| 维度 | 权重 | 评级 | 得分 | 扣分 |','|---|---:|---:|---:|---:|']
    reasons=[]
    for i,row in enumerate(rows,1):
        value=row['value']
        w=row['weight']
        label=row['label']
        earned=lost='—'
        grade={'NA':'不适用','unknown':'待核实'}.get(value,value+'/3')
        if value.isdigit():
            unit=100*w/(3*weight)
            earned=f'{unit*int(value):.2f}'
            lost=f'{unit*(3-int(value)):.2f}'
        table.append(f'| {label} | {w}% | {grade} | {earned} | {lost} |')
        if value in ('3','NA'):
            continue
        block=[f"**{label}"+(f"（扣 {lost} 分）" if lost!='—' else '（待核实）')+'**']
        for j,detail in enumerate(row['details'],1):
            block.append(f'- E{i}-{j} · {detail}')
        for source in report.get("assessment",{}).get("claims",[]):
            if source["id"] in row.get("claims",[]):
                name=source["source"]
                label="PR 正文" if name=="PR" else name
                if label and not re.search(r"[\r\n`<>]|https?://",label,re.I):
                    block.append(f"- {source['id']} · `{label}` · 字符偏移 {source['offset']}")
        for ref in row['refs']:
            temporary=report['prefix'] and ref.startswith(report['prefix'])
            origin=report.get('origins',{}).get(ref)
            item=links.get((*origin,ref)) if origin and not temporary else None
            if item:
                receipt=item['receipt']
                ident=f'[{ref}](https://github.com/{key.split(":",1)[1]}/pull/{n}#discussion_r{receipt})' if key.startswith('github:') and receipt.isdigit() else ref
                block.append(f"- {ident} · `{item['path']}:{item['line']}` · {item['title']}")
            else:
                ident='本次评分依据' if report['prefix'] and ref.startswith(report['prefix']) else ref
                block.append(f"- {ident} · {report['issues'][ref]}")
        reasons.append('\n'.join(block))
    points=report['points']
    total='暂不评分' if points is None else f'{points}/100'
    table.append(f'| **综合** | {weight}% 适用 | | **{total}** | {100-points if points is not None else "—"} |')
    lines=['\n'.join(table)]
    scope=report.get('coverage')
    if scope:
        summary=f"覆盖等级 {scope['grade']} · 已读差异 {scope['files']}/{scope['files']+scope['skipped']}"
        if scope['critical']:
            summary+=f" · 关键源码 {scope['covered']}/{scope['critical']}"
        if scope.get('evidence_total'):
            summary+=f" · 关键证据 {scope['evidence_covered']}/{scope['evidence_total']}"
        if scope.get('changed_files'):
            summary+=f" · 变更文件全文 {scope['changed_full']}/{scope['changed_files']}"
        lines.append(summary)
    if report.get("integration"):
        import sync_review
        lines.append(sync_review.report(report["integration"]))
    if weight!=100:
        lines.append('按适用项权重折算为百分制。')
    if report['gaps']:
        lines.append('\n'.join(report['gaps']))
    if reasons:
        lines.append('**扣分与依据**\n\n'+'\n\n'.join(reasons))
    prior=db.execute("""SELECT sha,artifact FROM tasks WHERE repo=? AND pr=? AND status='done'
        AND artifact_kind='score' AND fingerprint!=? ORDER BY completed DESC LIMIT 1""",(key,n,fp)).fetchone()
    if prior and points is not None:
        old=json.loads(prior[1])
        if old['points'] is not None and [x['value']=='NA' for x in rows]==[x['value']=='NA' for x in old['rows']]:
            lines.append(f"上次 `{prior[0][:10]}` {old['points']} 分，本次 {points-old['points']:+d} 分。")
    return '\n\n'.join(lines).replace('@','＠')
