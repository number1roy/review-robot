"""Import explicitly reviewed GitCode corrections. No remote writes or polling."""
import argparse
import json
from pathlib import Path
import re
import sqlite3

import agent
import context
import inline
import reports
from options import options
from platforms import HOSTS, Repo
from verification.evidence import digest


def require(condition, message):
    if not condition:
        raise ValueError(message)


def current(db, key, n):
    row = db.execute("""SELECT task_id,sha,base,review_json,artifact,answer,inline_json,fingerprint
        FROM tasks WHERE repo=? AND pr=? AND status='done'
        AND (review_json IS NOT NULL OR artifact_kind='score')
        AND (cmd NOT IN ('review fresh','incremental') OR baseline=1)
        ORDER BY completed DESC,rowid DESC LIMIT 1""", (key, n)).fetchone()
    require(row and row[3] and row[4], "最新任务缺少可修订的完整检视记录")
    return row


def table(body, state, changes):
    values = []
    rows = []
    used = set()
    for i, (label, weight) in enumerate(agent.DIMENSIONS):
        matches = re.findall(r"(?m)^\|\s*" + label + r"\s*\|\s*" + str(weight)
                             + r"%\s*\|\s*([0-3]/3|待核实|不适用)\s*\|[ \t]*$", body)
        require(len(matches) == 1, "评级行不完整或重复")
        value = {"待核实":"unknown", "不适用":"NA"}.get(matches[0], matches[0][0])
        values.append(value)
        reason = changes.get(label, {})
        refs = reason.get("refs", [])
        detail = reason.get("reason", "").strip()
        require(len(set(refs)) == len(refs) and set(refs) <= state["open"].keys() - used,
                "重复或非活动意见编号")
        require(bool(detail) == (value not in ("3", "NA")) and (detail or not refs), "扣分依据不匹配")
        used.update(refs)
        rows.append(dict(label=label, weight=weight, value=value, refs=refs,
                         details=[detail] if detail else [], evidence=detail))
    weight = sum(r["weight"] for r in rows if r["value"] != "NA")
    total = sum(r["weight"]*int(r["value"]) for r in rows if r["value"].isdigit())
    points = None
    if "**暂不评分**" not in body:
        require(weight and "unknown" not in values and not state.get("partial"), "不能为不完整检视打总分")
        points = (200*total+3*weight)//(6*weight)
        require(f"**{points}/100**" in body, "远端总分不匹配")
    state.update(score=points, weights=[v!="NA" for v in values], partial=points is None)
    return dict(rows=rows, points=points, gaps=["人工修订，尚未确认总分"] if points is None else [],
                issues=state["open"], origins=state.get("origins",{}), prefix="", manual=True)


def prepare(row, change, summary, comments, files, actor, name, fingerprint):
    task, sha, base, raw, _, _, plan, _ = row
    require((task,sha,base)==(change["task"],change["head"],change["base"]), "任务或版本已变化")
    state = json.loads(raw)
    require(state["head"] == sha and state.get("base") == base, "历史快照不匹配")
    require(str(summary["user"]["id"]) == actor and
            summary["body"].rstrip().endswith(f"<!-- review-twin:{name}:{task} -->"), "汇总归属错误")
    places = {f["path"]:inline.additions(f["diff"]) for f in files}
    updates = {}
    for key, patch in change["issues"].items():
        status, reason = patch["status"], patch["reason"].strip()
        require(reason and status in ("fixed","obsolete","false_positive","open","partially_fixed"), "无效状态")
        issue = state["open"].get(key) or state.get("archive",{}).get(key,{}).get("issue")
        require(issue, "未知问题编号")
        closed = status in ("fixed","obsolete","false_positive")
        x = comments[str(patch["comment"])]
        require(str(x["user"]["id"]) == actor and x["body"].startswith((f"**{name} · {key}**", f"**{name} · {key} · "))
                and x.get("resolved") is closed, "行内意见归属或解决状态不匹配")
        info = dict(status=status,evidence=reason,head=sha,base=base,comment=str(x["id"]),
                    discussion=x["discussion_id"],content=digest(x["body"]))
        state.setdefault("manual",{})[key] = info
        state.setdefault("checks",{})[key] = dict(status=status,evidence=reason)
        if closed:
            state["open"].pop(key,None)
            state.setdefault("archive",{})[key] = dict(status=status,issue=issue)
            for field in ("anchors","risks","origins","symbols","categories"):
                state.get(field,{}).pop(key,None)
        else:
            path, line = patch["path"], patch["line"]
            require(x["diff_position"]["start_new_line"] == line and places.get(path,{}).get(line),
                    "新行无法定位至新增代码")
            severity = patch["severity"]
            require(severity in ("P0","P1","P2","P3"), "等级错误")
            title = patch["title"].strip()
            require(title and title in x["body"], "意见标题不匹配")
            code = places[path][line]
            state.setdefault("anchors",{})[key] = [path,line,code,title]
            state.setdefault("risks",{})[key] = [severity,patch.get("category") in ("test_gap","functional_gap")]
            state.setdefault("categories",{})[key] = patch.get("category","correctness")
            state.setdefault("archive",{}).pop(key,None)
            state["open"][key] = f"`{path}:{line}` · {severity} · {title} {reason}"
            state.setdefault("origins",{})[key] = [task,sha]
            updates[key] = dict(issue=key,path=path,line=line,title=title,code=code,severity=severity,
                                state="sent",receipt=x["discussion_id"],comment_id=str(x["id"]),body=reason)
    active = [x for x in json.loads(plan or "[]") if x["issue"] not in change["issues"]]
    state.pop("assessment",None)
    report = table(summary["body"],state,change["ratings"])
    report["summary_id"] = str(summary["id"])
    return (json.dumps(state,ensure_ascii=False),json.dumps(report,ensure_ascii=False),
            summary["body"],json.dumps(active+list(updates.values()),ensure_ascii=False),fingerprint)


def store(db, key, n, row, result, token):
    stamp = digest([key,n,row,result])
    if not token:
        return stamp
    with db:
        db.execute("BEGIN IMMEDIATE")
        require(row == current(db,key,n), "本地记录已变化")
        require(not db.execute("SELECT 1 FROM tasks WHERE repo=? AND pr=? AND status IN ('pending','running')",
                               (key,n)).fetchone(), "存在在途任务")
        db.execute("""CREATE TABLE IF NOT EXISTS review_revisions(
            stamp TEXT PRIMARY KEY,repo TEXT,pr INTEGER,task TEXT,original TEXT,revised TEXT,
            recorded TEXT DEFAULT CURRENT_TIMESTAMP)""")
        if row[3:] == result and db.execute("SELECT 1 FROM review_revisions WHERE stamp=? AND repo=? AND pr=?",
                                            (token,key,n)).fetchone():
            return "unchanged"
        require(stamp == token, "修订内容变化，请重新预览")
        db.execute("INSERT INTO review_revisions(stamp,repo,pr,task,original,revised) VALUES(?,?,?,?,?,?)",
                   (stamp,key,n,row[0],json.dumps(row),json.dumps(result)))
        db.execute("""UPDATE tasks SET review_json=?,artifact=?,answer=?,inline_json=?,fingerprint=?,
                     artifact_kind='score' WHERE repo=? AND task_id=?""", (*result,key,row[0]))
    return "applied"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database",type=Path)
    parser.add_argument("change",type=Path)
    parser.add_argument("--config",type=Path,default=Path("config.json"))
    parser.add_argument("--apply",metavar="PREVIEW_DIGEST")
    args = parser.parse_args()
    cfg, change = [json.loads(f.read_text()) for f in (args.config,args.change)]
    entry = next(x for x in cfg["repositories"] if x["platform"]=="gitcode" and x["repo"]==change["repo"])
    repo = Repo(entry)
    n = int(change["pr"])
    mode = "rw" if args.apply else "ro"
    db = sqlite3.connect(args.database.resolve().as_uri()+"?mode="+mode,uri=True)
    row = current(db,repo.key,n)
    repo.url = HOSTS["gitcode"]
    actor = str(repo.api("/user")["id"])
    repo.url += "/repos/"+repo.slug
    require(repo.head(n)==change["head"], "远端版本变化")
    meta = dict(repo.snapshot)
    opts = options(cfg)
    related = context.lookup(repo,meta,opts)
    context.common_base(repo,n,meta,change["head"])
    require(meta.get("base") == row[2], "目标版本变化")
    meta.update(related_hash=digest(related),policy_hash=digest(opts))
    fp = reports.fingerprint("score",change["head"],meta)
    summary = next(x for x in repo.comments(n) if str(x["id"])==str(change["summary"]))
    comments = {str(x["id"]):x for x in repo.inline_comments(n)}
    repo.limits = opts["module_chars"],opts["max_modules"]
    files,_ = repo.changes(n)
    new = prepare(row,change,summary,comments,files,actor,cfg["name"],fp)
    require(repo.head(n)==row[1] and repo.snapshot.get("base")==row[2], "读取过程中版本变化")
    print(json.dumps(dict(pr=n,task=row[0],updates=change["issues"],ratings=json.loads(new[1])["rows"]),
                     ensure_ascii=False,indent=2))
    print(store(db,repo.key,n,row,new,args.apply))


if __name__ == "__main__":
    main()
