"""Verified upstream imports in large integration PRs. Never check out PR content."""
import fcntl
import json
import logging
from pathlib import Path
import re
import subprocess
from collections import Counter

import context

import delta
import efficiency
import inline
import planning
from verification.evidence import digest


def require(ok):
    if not ok:
        raise delta.Unavailable("unverified integration scope")


def paths(root, old, head, rename=False):
    raw = delta.git(root, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z",
                    "-M" if rename else "--no-renames", old, head, "--")
    return [p.decode() for p in raw.split(b"\0") if p]


def patches(root, old, head, rename=False):
    names = paths(root, old, head, rename)
    require(0 < len(names) <= 10000)
    raw = delta.git(root, "diff", "--no-ext-diff", "--no-textconv", "--unified=3",
                    "-M" if rename else "--no-renames", old, head, "--")
    require(len(raw) <= 64000000)
    chunks = re.split(rb"(?m)^diff --git ", raw)[1:]
    require(len(names) == len(chunks) == len(set(names)))
    return dict(zip(names, chunks))


def hunk(chunk):
    match = re.search(rb"(?m)^@@ ", chunk)
    return chunk[match.start():].decode() if match else ""


def inspect(root, base, head, dev):
    """Only exclude changes proved identical to an actual merged upstream parent."""
    require(all(re.fullmatch("[0-9a-f]{40}", s or "") for s in (base, head, dev)))
    delta.git(root, "merge-base", "--is-ancestor", base, head)
    upstream = delta.git(root, "merge-base", "--all", dev, head).decode().strip()
    require(re.fullmatch("[0-9a-f]{40}", upstream) and upstream not in (head, base))
    merges = delta.git(root, "rev-list", "--first-parent", "--merges", "--parents",
                       base + ".." + head).decode().splitlines()
    require(any(upstream in line.split()[2:] for line in merges))
    authored = patches(root, upstream, head)
    require(len(authored) <= 600 and sum(map(len, authored.values())) <= 8000000)
    target = patches(root, base, head, True)
    # A revert to the target version is not a PR change. Avoid treating
    # such paths (or ambiguous sides of renames) as new defects.
    require(authored.keys() <= target.keys())
    imported = target.keys() - authored.keys()
    require(len(imported) > len(target) // 2)
    # Overlap means the final version differs from both branches. It may be
    # conflict resolution, so retain it and never assert a conflict from text.
    upstream_changes = set(paths(root, base, upstream))
    overlap = upstream_changes & authored.keys()
    latest = patches(root, head+"^1", head) if paths(root, head+"^1", head) else {}
    files, preview, anchors = [], [], {}
    for name, chunk in authored.items():
        require(context.permitted(name))
        diff = hunk(chunk)
        require(diff and not re.search(rb"(?m)^(?:old mode|new mode|new file mode 1[26]0000)", chunk))
        f = dict(path=name, diff=diff)
        if b"\nnew file mode " in chunk:
            f["created"] = True
        elif b"\ndeleted file mode " in chunk:
            f["deleted"] = True
        else:
            f["modified"] = True
        files.append(f)
        anchors[name] = inline.additions(hunk(target.get(name, b"")))
        if name in latest and hunk(latest[name]):
            preview.append(dict(path=name, diff=hunk(latest[name]), latest_only=True))
    recent = {f["path"] for f in preview}
    rank = {"operator":0, "framework":1, "tests":2, "config":3, "docs":4}
    files.sort(key=lambda f: (f["path"] not in recent, f["path"] not in overlap,
                               rank[planning.module(f["path"])], f["path"]))
    return dict(root=root, files=files, preview=preview, anchors=anchors, imported=imported,
                info=dict(upstream=upstream, target_files=len(target), imported=len(imported),
                          authored=len(files), latest=len(recent), overlap=sorted(overlap)))


def fetch(db_path, repo, n, meta, head):
    require(repo.key.lower() == 'gitcode:ascend/mindie-sd')
    root = Path(db_path).parent/".review-git"/"integration-mindie"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root/"sync.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not (root/"HEAD").exists():
            delta.git(root, "init", "--bare", ".")
        delta.git(root, "fetch", "--no-tags", "--depth=64", "https://gitcode.com/Ascend/MindIE-SD.git",
                  "+refs/heads/dev:refs/sync/dev", "+refs/heads/experimental:refs/sync/base",
                  f"+refs/merge-requests/{int(n)}/head:refs/sync/pr")
        dev, base, tip = delta.git(root, "rev-parse", "refs/sync/dev", "refs/sync/base",
                                   "refs/sync/pr").decode().splitlines()
        require((base, tip) == (meta["base"], head))
        return inspect(root, base, head, dev)


def detect(db_path, repo, n, meta, head, skipped):
    if (skipped < 100 or repo.key.lower() != "gitcode:ascend/mindie-sd"
            or meta.get("base_ref") != "experimental" or not meta.get("base")):
        return None
    try:
        return fetch(db_path, repo, n, meta, head)
    except (delta.Unavailable, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        logging.warning("integration fallback %s", type(exc).__name__)
        return None


def resume_pending(db, repo, pr, head, base, materials, policy):
    """A partial restart supersedes deduplication, not the last valid baseline."""
    row = db.execute("""SELECT baseline, artifact FROM tasks
        WHERE repo=? AND pr=? AND sha=? AND base IS ? AND materials=? AND review_policy=?
        AND status='done' AND cmd IN ('review','recheck','review fresh')
        ORDER BY completed DESC,rowid DESC LIMIT 1""",
        (repo, pr, head, base, materials, policy)).fetchone()
    if not row or row[0] != 0 or not row[1]:
        return False
    return bool(json.loads(row[1]).get("integration"))


def partition_history(db, data, plan, memory):
    """Keep inherited issues recoverable without submitting them for deductions."""
    prior = memory.previous
    active = dict(prior.get("open", {}))
    locations = {}
    inherited = {}
    for key, text in list(active.items()):
        anchor = prior.get("anchors", {}).get(key)
        legacy = re.match(r"^`([^`]+?)\s*(?::\d+)?`", text)
        name = anchor[0] if anchor else legacy[1] if legacy else None
        if name in plan["imported"]:
            inherited[key] = active.pop(key)
        elif name:
            locations[key] = name
    plan["inherited"] = inherited
    # Group for display only. Never close a distinct discussion on this basis.
    related = {}
    for key in inherited:
        anchor = prior.get("anchors", {}).get(key)
        if anchor and len(anchor) >= 4:
            api = re.search(r"\b[a-zA-Z_]\w*(?:\.\w+)+", anchor[2])
            if api and re.search("逐位|字节|bitwise|bit.exact", anchor[3], re.I):
                related.setdefault(api[0], []).append(key)
    plan["related"] = [ids for ids in related.values() if len(ids)>1]
    plan["history"] = set(locations.values()) if not memory.fresh else set()
    first = dict(prior.get("first_seen", {}))
    if active.keys() - first.keys():
        for sha, raw in db.execute("""SELECT sha,review_json FROM tasks
            WHERE repo=? AND pr=? AND status='done' AND review_json IS NOT NULL
            ORDER BY completed,rowid""", (data["repository"], data["pr"])):
            record = json.loads(raw)
            if record.get("head") == sha:
                for k in record.get("ids", {}).values():
                    if k in active:
                        first.setdefault(k, sha)
    memory.previous = dict(prior, open=active, first_seen=first)
    if memory.fresh:
        return {}
    # A historical overall comment may have a file path but no inline receipt.
    anchors = dict(prior.get("anchors", {}))
    for key, name in locations.items():
        anchors.setdefault(key, [name, 1])
    return dict(memory.previous, anchors=anchors)


def attach(data, plan, db, memory, fp, opts):
    plan.update(db=db, preview_limit=min(opts["module_chars"],opts["session_input_limit"]//2), identity=digest([fp, data["repository"], data["pr"], plan["info"]]))
    data.update(files=plan["files"], skipped=0, _sync=plan, integration=plan["info"])
    data.pop("_skip_reasons", None)
    memory.sid = ""  # Never resume a conversation about the unfiltered target diff.
    old = partition_history(db, data, plan, memory)
    data["snapshot"] = dict(data["snapshot"], changed_files=len(plan["files"]),
                            merge_base=plan["info"]["upstream"])
    data["_pinned_read"] = lambda name, ref, limit: read_blob(plan["root"], name, ref, limit)
    return old


def read_blob(root, name, ref, limit):
    require(context.permitted(name) and re.fullmatch("[a-f0-9]{40}", ref))
    entry = delta.git(root, "ls-tree", "-z", ref, "--", ":(literal)" + name)
    mode, sep, filename = entry.partition(b"\t")
    require(sep and filename == name.encode()+b"\0" and mode.startswith((b"100644 blob ", b"100755 blob ")))
    oid = mode.split()[-1].decode()
    require(int(delta.git(root, "cat-file", "-s", oid)) <= limit)
    return delta.git(root, "cat-file", "blob", oid).decode()


def restore_history(plan, memory):
    if not memory.result:
        return
    old = memory.previous
    inherited = plan["inherited"]
    memory.result["open"].update(inherited)
    for field in ("anchors", "risks", "symbols", "categories"):
        for k in inherited:
            if k in old.get(field, {}):
                memory.result.setdefault(field, {})[k] = old[field][k]
    memory.result["inherited"] = sorted(inherited)
    memory.result["integration"] = plan["info"]


def pieces(f, size):
    """Keep line numbers for oversized added text. Never split a modification blindly."""
    if len(f["diff"].encode()) <= size:
        return [f]
    if not f.get("created"):
        return []
    lines = f["diff"].split("\n")[1:]
    if lines and not lines[-1]:
        lines.pop()
    if lines and lines[-1].startswith("\\ No newline"):
        lines.pop()
    if not lines or not all(line.startswith("+") for line in lines):
        return []
    sections = []
    start, used = 0, 0
    for i, line in enumerate(lines):
        cost = len(line.encode()) + 1
        if cost + 64 > size:
            return []
        if used + cost + 64 > size:
            sections.append((start, i))
            start, used = i, 0
        used += cost
    sections.append((start, len(lines)))
    return [dict(path=f["path"], part=i+1, parts=len(sections),
                 diff=f"@@ -0,0 +{a+1},{b-a} @@\n"+"\n".join(lines[a:b])+"\n")
            for i, (a,b) in enumerate(sections)]


def batches(files, size):
    groups, blocked = [], []
    used = 0
    for f in files:
        parts = pieces(f, size)
        if not parts:
            blocked.append(f["path"])
        for item in parts:
            cost = len(item["diff"].encode())
            if not groups or used + cost > size or item.get("part"):
                groups.append([])
                used = 0
            groups[-1].append(item)
            used += cost
    return groups, blocked


def run_batches(data, packet, opts, stats, invoke, path, rules, route, operator_rules):
    """Persist only completed model responses, never mere scheduling or classification."""
    plan = data["_sync"]
    db = plan["db"]
    size = min(opts["module_chars"], opts["session_input_limit"])
    groups, blocked = batches(data["files"], size)
    key = digest([plan["identity"], path, rules, size, [f["path"] for f in data["files"]]])
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS sync_batches(
            scope TEXT, batch TEXT, result TEXT NOT NULL, PRIMARY KEY(scope,batch))""")
        db.execute("""CREATE TABLE IF NOT EXISTS sync_rotation(
            scope TEXT PRIMARY KEY, next_index INTEGER NOT NULL)""")
        if data["command"] == "review fresh":
            db.execute("DELETE FROM sync_batches WHERE scope=?", (key,))
            db.execute("DELETE FROM sync_rotation WHERE scope=?", (key,))
    cursor = db.execute("SELECT next_index FROM sync_rotation WHERE scope=?", (key,)).fetchone()
    start = cursor[0] if cursor else 0
    cached = dict(db.execute("SELECT batch,result FROM sync_batches WHERE scope=?", (key,)))
    required = Counter(f["path"] for group in groups for f in group)
    seen = Counter()
    count = 0
    deferred = Counter()
    # Rotate attempts independently of completion. Keep synthesis order
    # deterministic even if a previous route or input repeatedly failed.
    completed = {}
    for offset in range(len(groups)):
        index = (start + offset) % len(groups)
        group = groups[index]
        token = digest(group)
        if token in cached:
            row = json.loads(cached[token])
        else:
            if count >= opts["max_modules"] or not efficiency.available(
                stats, 3, estimate=(stats or {}).get("main_estimate", 0) + size + 32000
            ):
                deferred['budget'] += 1
                continue
            count += 1
            with db:
                db.execute("INSERT OR REPLACE INTO sync_rotation VALUES(?,?)",
                           (key, (index + 1) % len(groups)))
            try:
                chosen, topics, uncertain = route(dict(data, files=group), path)
                if uncertain:
                    deferred['routing'] += 1
                    continue
                scope = dict(packet["file_scope"], status="subset")
                chunk = dict(packet, file_scope=scope, files=group)
                result = planning.summarize(chunk, [group], chosen,
                    rules + (operator_rules(topics) if chosen else ""), path, invoke,
                    rules, stats, opts["session_input_limit"])
                if not result:
                    deferred['input'] += 1
                    continue
                row = result[0]
                row["operator"] = bool(chosen)
                with db:
                    db.execute("INSERT OR REPLACE INTO sync_batches VALUES(?,?,?)",
                               (key, token, json.dumps(row, ensure_ascii=False)))
            except efficiency.BudgetExceeded:
                deferred['budget'] += 1
                count = opts['max_modules']
                continue
        completed[index] = row
        seen.update(f["path"] for f in group)
    modules = [completed[i] for i in sorted(completed)]
    done = {p for p in required if seen[p] == required[p]}
    counts = {}
    for f in data["files"]:
        name = f["path"]
        topic = "/".join(name.split("/")[:2]) if name.count("/") >= 2 else planning.module(name)
        if not re.fullmatch(r"[\w./-]{1,100}", topic):
            topic = planning.module(name)
        slot = counts.setdefault(topic, [0,0])
        slot[0] += int(name in done)
        slot[1] += 1
    plan["done"] = done
    progress = dict(deferred=dict(deferred), related=plan.get("related", []), files=len(done), total=len(data["files"]), batches=len(modules),
                    total_batches=len(groups), blocked=blocked, topics=counts,
                    inherited=sorted(plan["inherited"]), **plan["info"])
    progress["evidence"] = test_report(data.get("snapshot",{}), data.get("head"))
    data["_progress"] = progress
    if stats is not None:
        stats["integration"] = progress
    for i, row in enumerate(modules, 1):
        if row.get("gap"):
            row["gap_id"] = f"G{i}"
    return modules


def test_report(meta, head):
    """Only quote numeric, revision-pinned observations, never infer execution."""
    body = meta.get("body") or ""
    section = re.split(r"(?im)^#{1,3} +(?:test report|测试报告) *\r?$", body)
    if len(section) != 2 or not head:
        return ""
    current = re.split(r"(?m)^#|^\*\*历史", section[1])[0]
    if head not in current:
        return ""
    rows = re.findall(r"(?m)^\| *([\w .-]{2,32}) *\| *(\d{1,7}) 项通过，(\d{1,7}) 项跳过", current)
    if not rows:
        return ""
    return "作者报告（未独立复跑）：" + "；".join(
        f"{name.strip()} {ok} 通过、{skip} 跳过" for name, ok, skip in rows[:3]) + "。"


def report(progress):
    topics = "、".join(f"{k} {a}/{b}" for k,(a,b) in progress["topics"].items())
    line = (f"目标差异 {progress['target_files']} 个文件，已核对与上游 `{progress['upstream'][:10]}` "
            f"一致的路径 {progress['imported']} 个。独立变更完整分段 {progress['files']}/{progress['total']}，"
            f"最新提交差异 {progress['latest_sent']}/{progress['latest']}。")
    if progress["inherited"]:
        groups = progress.get("related", [])
        remaining = [k for k in progress["inherited"] if not any(k in g for g in groups)]
        labels = remaining + ["同类（"+" / ".join(g)+"）" for g in groups]
        line += " 上游历史意见单列，不重复扣分：" + "、".join(labels) + "。"
    if progress["blocked"]:
        line += f" {len(progress['blocked'])} 个文件无法安全分片。"
    if progress["batches"] < progress["total_batches"]:
        reasons = {"budget":"轮次或用量限制", "routing":"算子归属不确定", "input":"请求超限"}
        details = "、".join(f"{reasons[k]} {v} 段" for k,v in progress["deferred"].items())
        line += f" {details}。同一版本再次 review 或 recheck 可继续。"
    if progress.get("abridged"):
        line += " 汇总超出预算，需人工复核分段结果。"
    if progress.get("evidence"):
        line += " " + progress["evidence"]
    return line + "\n\n" + topics.replace("@", "＠")[:450]


RULES = """
integration 是宿主通过 Git 校验的范围。上游同步的相同路径只做一致性核对，不归因、不打分。
本次只审查相对 upstream 的独立差异，overlap 是需重点检查的两侧同时变更。latest_only 仅为
最新提交的定位线索，不能据此宣称已经通读整个文件。part/parts 为文件连续片段，勿用单段推断全文。
核对 PR 正文中当前提交的 Test Report，区分实际结果、计划和历史记录，未完成分段时也应说明已有证据。
modules 中同一根因跨文件只提一次，注明关联路径。按现有证据给出阶段意见，未读代码不推断。
"""


def priority(data):
    plan = data["_sync"]
    # Limit duplicate routing on a large merge commit. Its complete author
    # deltas still travel through classified module passes.
    room = plan["preview_limit"]
    selected = []
    for f in plan["preview"]:
        size = len(json.dumps(f, ensure_ascii=False).encode())
        if size <= room:
            selected.append(f)
            room -= size
    return dict(data, files=selected)


def prepare_main(data, packet, modules, prompt, opts):
    plan = data["_sync"]
    progress = data["_progress"]
    packet["integration"] = dict(plan["info"], reviewed=progress["files"],
                                 complete=progress["files"] == progress["total"])
    # Keep original history in the primary pass. Module-only excerpts and
    # optional context must not evict it.
    ctx = dict(packet["context"])
    protected = plan["history"] | set(data.get("_critical", []))
    ctx["head"] = {p:t for p,t in ctx.get("head", {}).items() if p in protected}
    ctx["before"] = {}
    ctx["fragments"] = [x for x in ctx.get("fragments", []) if x["path"] in protected]
    ctx.pop("changed", None)
    packet["context"] = ctx
    packet["modules"] = list(modules)
    budget = 2 * opts["session_input_limit"] - len(prompt.encode()) - 12000
    for row in modules:
        row.pop("supplied_diffs", None)
    if len(json.dumps(packet, ensure_ascii=False).encode()) > budget:
        # Keep the original candidates for independent verification even
        # when the primary synthesis cannot fit all module summaries.
        modules = packet["modules"] = [dict(row, contracts=row["contracts"][:400])
                                       for row in modules]
        plan["abridged"] = progress["abridged"] = True
        # Prefer a bounded partial result over aborting when accumulated
        # findings alone would exceed the synthesis window.
        modules.sort(key=lambda row: min((f["severity"] for f in row["findings"]), default="Z"))
        while modules and len(json.dumps(packet, ensure_ascii=False).encode()) > budget:
            modules.pop()


def account(data, packet):
    plan = data["_sync"]
    sent = {f["path"] for f in packet["files"]}
    data["_progress"]["latest_sent"] = len(sent)
    plan["visible"] = sent | plan["done"] | set(packet["context"].get("head", {}))
    packet["module_only"] = sorted(plan["done"] - sent)
    packet["unread_files"] = sorted({f["path"] for f in data["files"]} - plan["done"])
    data["_module_full"] = {f["path"] for f in data["files"]
                            if f["path"] in plan["done"] and f.get("created")}


def finalize(data, answer, packet):
    plan = data["_sync"]
    if plan.get("abridged"):
        answer.update(partial=True, gap="分段契约摘要超过汇总上限，需要进一步核对。")
    if packet.get("unread_files"):
        answer.update(partial=True, gap=f"独立变更中还有 {len(packet['unread_files'])} 个文件未完成分段检视。")
    for f in answer["findings"]:
        # A dev-relative addition can be an unchanged or renamed target line.
        if f["side"] == "new" and plan["anchors"].get(f["path"], {}).get(f["line"]) != f["code"].strip():
            f.update(side="none", line=0, code="")
