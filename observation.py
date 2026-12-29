"""Aggregate existing review history locally. Does not invoke reviewers or print comments."""

import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
from migration.tools import readonly


def report(db):
    modes = Counter()
    prs = Counter()
    checks = Counter()
    reviews = Counter()
    added = 0
    new_rounds = 0
    partial = 0
    for repo, n, cmd, raw in db.execute("""SELECT repo,pr,cmd,review_json FROM tasks
        WHERE status='done' AND review_json IS NOT NULL AND cmd IN ('review','review fresh','recheck')"""):
        data = json.loads(raw)
        modes[cmd] += 1
        prs[repo, n] += 1
        if cmd != "recheck":
            continue
        reviews[repo, n] += 1
        checks.update(
            item.get("status", "unknown") for item in data.get("checks", {}).values()
        )
        new = len(data.get("ids", {}))
        added += new
        new_rounds += int(new > 0)
        partial += int(bool(data.get("partial")))
    total = sum(checks.values())
    items = [
        ("独立 PR", len(prs)),
        ("review", modes["review"]),
        ("review fresh", modes["review fresh"]),
        ("recheck", modes["recheck"]),
        ("有复检的 PR", len(reviews)),
        ("至少三次复检的 PR", sum(v >= 3 for v in reviews.values())),
        ("部分覆盖复检", partial),
        ("带新增结果编号的复检", new_rounds),
        ("复检结果编号总数（可含回归和复用）", added),
    ]
    lines = [
        "# 本地检视观察基线",
        "",
        "统计完成且有结构化记录的完整检视命令和复检命令，按任务计次。",
        "",
        "| 指标 | 数量 |",
        "|---|---:|",
    ]
    lines.extend(f"| {label} | {v} |" for label, v in items)
    lines.extend(
        [
            "",
            "## 历史问题复核",
            "",
            "同一问题多轮复核逐次统计。状态来自机器人，未经人工标注，不能作为准确率。",
            "",
            "| 状态 | 次数 | 占比 |",
            "|---|---:|---:|",
        ]
    )
    for label, v in checks.most_common():
        lines.append(f"| {label} | {v} | {v / total:.1%} |")
    lines.append(f"| 合计 | {total} | {'100%' if total else '—'} |")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    with closing(readonly(parser.parse_args().source)) as db:
        print(report(db))
