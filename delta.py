"""Read the net change between two validated revisions, without checking out code."""
import fcntl
import hashlib
import os
from pathlib import Path
import re
import subprocess

import agent


class Unavailable(Exception):
    pass


def git(root,*args):
    env = dict(PATH=os.getenv('PATH','/usr/bin:/bin'), GIT_TERMINAL_PROMPT='0',
               GIT_CONFIG_GLOBAL=os.devnull,GIT_CONFIG_NOSYSTEM='1',GIT_ALLOW_PROTOCOL='https',
               GIT_NO_REPLACE_OBJECTS='1',LC_ALL='C')
    result=subprocess.run(['git','-c','core.hooksPath=/dev/null','-c','core.quotePath=false',*args],
                          cwd=root,env=env,capture_output=True,timeout=agent.remaining(120))
    if result.returncode:
        raise Unavailable('无法核实提交关系或读取仓库缓存')
    return result.stdout


def compare(root,old,new):
    git(root,'merge-base','--is-ancestor',old,new)
    def diff(*args):
        return git(root,'diff','--no-ext-diff','--no-textconv','--no-renames',*args,old,new,'--')
    paths=diff('--name-only','-z').decode().strip('\0').split('\0')
    if paths==['']:
        return []
    if len(paths)>500:
        raise Unavailable('增量文件过多')
    raw=diff('--unified=3')
    if len(raw)>500000:
        raise Unavailable('增量超过读取上限')
    chunks=re.split(r'(?m)^diff --git ',raw.decode())[1:]
    if len(paths)!=len(chunks):
        raise Unavailable('无法核对增量路径')
    files=[]
    for path,chunk in zip(paths,chunks):
        h=re.search('(?m)^@@ ',chunk)
        if not h:
            raise Unavailable('存在二进制、权限或无文本变更')
        files.append(dict(path=path,diff=chunk[h.start():]))
    if sum(len(x['diff']) for x in files)>60000:
        raise Unavailable('增量超过检视上限')
    return files


def fetch(db_path,repo,n,old,new):
    if not all(re.fullmatch('[0-9a-f]{40}',v or '') for v in (old,new)):
        raise Unavailable('提交 ID 不完整')
    root=Path(db_path).parent/'.review-git'/hashlib.sha256(repo.key.encode()).hexdigest()
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    host,kind=('github.com','pull') if repo.github else ('gitcode.com','merge-requests')
    url=f'https://{host}/{repo.slug}.git'
    with (root/'cache.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        if not (root/'HEAD').exists():
            git(root,'init','--bare','.')
            git(root,'remote','add','origin',url)
        if git(root,'remote','get-url','origin').decode().strip()!=url:
            raise Unavailable('缓存来源不匹配')
        git(root,'fetch','--no-tags','--depth=64','--filter=blob:none','origin',
            f'+refs/{kind}/{int(n)}/head:refs/review/{int(n)}')
        if git(root,'rev-parse',f'refs/review/{int(n)}').decode().strip()!=new:
            raise Unavailable('远端引用已变化')
        return compare(root,old,new)


def baseline(db,key,n):
    row=db.execute("""SELECT sha,base FROM tasks WHERE repo=? AND pr=? AND status='done'
        AND (baseline=1 OR (baseline IS NULL AND cmd IN ('review','recheck') AND review_json IS NOT NULL))
        ORDER BY completed DESC,rowid DESC LIMIT 1""",(key,n)).fetchone()
    return row


def scope(old,files):
    touched={f['path'] for f in files}
    selected={}
    for issue,text in old.get('open',{}).items():
        location=old.get('anchors',{}).get(issue)
        if (location and location[0] in touched) or any('`'+p+':' in text for p in touched):
            selected[issue]=text
    return selected


def stats(data):
    files=data['files']
    counts=[sum(line.startswith(mark) for f in files for line in f['diff'].splitlines()) for mark in '+-']
    return f"**增量检视** `{data['since'][:10]}` → `{data['head'][:10]}` · {len(files)} 个文件 · +{counts[0]} / −{counts[1]}"


def render(data,answer,memory):
    import inline, adjudication
    texts,plan=inline.prepare(data['files'],answer['findings'])
    actual={f['path']:inline.additions(f['diff']) for f in data['full_files']}
    plan=[x for x in plan if actual.get(x['path'],{}).get(x['line'])==x['code']]
    old=memory.previous
    selected=scope(old,data['files'])
    unrelated={k:v for k,v in old.get('open',{}).items() if k not in selected}
    memory.previous=dict(old,open=selected)
    checks=[c for c in answer['followup'] if c['id'] in selected]
    note=memory.record(data,dict(answer,findings=texts,followup=checks),None,[],answer['partial'])
    memory.result['open'].update(unrelated)
    adjudication.decide(answer['findings'],memory.result,old,True)
    memory.result['untouched']=list(unrelated)
    memory.result['score']=old.get('score')
    memory.result['weights']=old.get('weights',[])
    memory.result['score_head']=old.get('score_head',old.get('head'))
    memory.result['mode']='incremental'
    memory.result['incomplete_delta']=bool(answer['partial'])
    memory.previous=old
    memory.inline_plan=inline.bind(memory,plan)
    anchored={x['index'] for x in plan}
    lines=[stats(data),f"新增问题 {len(texts)} 项。"]
    if note:
        lines.append(note)
    if unrelated:
        lines.append('本轮未涉及：'+'、'.join(unrelated))
    lines.extend(f"- {memory.result['ids'][str(i)]} · {text}"  for i,text in enumerate(texts,1) if i not in anchored)
    if answer['partial']:
        lines.append('覆盖不完整：'+answer['gap'])
    return '\n\n'.join(lines).replace('@','＠')
