"""Bound rechecks to historical issues and evidence of changed behaviour."""

from collections import Counter
import inline
import planning
from verification.evidence import digest

GUIDE = """
本轮是定向复检。changed_files 为差异摘要有变化的路径，包含删除或移出 PR 的文件，不等于新增问题。recheck_scope 中 changed_lines 是相对于上轮首次看到的 PR 新增行号，
不证明因果。优先逐项核实 previous.open，再追踪修复对调用方、被调用方和测试的影响。
相同根因只更新原编号。未改变的代码只补报有现实路径的严重缺陷或重大错误声明。
不追加假设边界、测试增强、可选优化。无论范围如何，保留实质性高风险发现。
范围未知时不要声称问题由本轮引入。不要把其他模块缺失或未运行设备测试作为新的代码意见。
"""

VERIFY = """
对复检中新候选独立反证。reachability 写具体可达的调用链或已声明的可执行场景，
不能证明则留空。consequence 仅在能证明实际错误结果、越界、安全风险、不可用或
重大指标失实时选 defect 或 invalid_claim。仅测试增强、潜在优化、假设场景选 advisory。
若旧行的问题由本轮其他行触发，cause_path、cause_line、cause_code 必须逐字引用
changed_lines 中的致因行，并在 reachability 解释因果关系，否则填空串、0、空串。
其他项目用 unknown 和空字段。
"""


def snapshot(files):
    # Only fingerprints are durable. No source copies in the session database.
    return {
        f["path"]: sorted(
            {digest(s)[:32] for s in inline.additions(f["diff"]).values() if s}
        )
        for f in files
    }


def scope(previous, head, base, files, skipped):
    prior = previous.get("line_snapshot")
    same_base = bool(base and previous.get("base") == base)
    same = same_base and previous.get("head") == head
    mode = (
        "same" if same else "compared" if same_base and prior is not None else "unknown"
    )
    if skipped or len({f["path"] for f in files}) != len(files):
        mode = "unknown"
    changed = {}
    if mode == "compared":
        # A move between files is not sufficient evidence of a new defect.
        known = {h for hashes in prior.values() for h in hashes}
        for f in files:
            lines = inline.additions(f["diff"])
            new = [n for n, s in lines.items() if s and digest(s)[:32] not in known]
            if new:
                changed[f["path"]] = new
    hashes = previous.get("file_snapshot", {})
    changed_files = []
    if mode == "compared":
        current = {f["path"]: digest(f["diff"]) for f in files}
        changed_files = sorted(
            p for p in set(current) | set(hashes) if current.get(p) != hashes.get(p)
        )
    return dict(mode=mode, changed_lines=changed, changed_files=changed_files)


def origin(scope, finding, index):
    if scope["mode"] == "unknown":
        return "unknown"
    line = inline.anchor(index, finding)
    if line and line in scope["changed_lines"].get(finding["path"], ()):
        return "changed"
    return "prior"


def disposition(scope, finding, source, verdict, index):
    """Only independently supported material exceptions may expand the issue list."""
    if not verdict or verdict.get("status") != "open":
        return "deferred"
    if (
        verdict.get("consequence") not in ("defect", "invalid_claim")
        or not planning.coherent(verdict.get("reachability", ""))
        or not planning.coherent(verdict.get("evidence", ""))
    ):
        return "advisory"
    if source == "changed":
        return "changed"
    path = verdict.get("cause_path", "")
    line = verdict.get("cause_line", 0)
    code = verdict.get("cause_code", "").strip()
    if (
        type(line) is int
        and line in scope["changed_lines"].get(path, ())
        and code
        and index.get(path, {}).get(line) == code
    ):
        return "indirect"
    if (
        finding["severity"] == "P2"
        and finding["value"] == "high"
        and inline.anchor(index, finding)
    ):
        return "material"
    return "advisory"


def summary(record, reused=()):
    counts = Counter(v["status"] for v in record["checks"].values())
    other = counts["obsolete"] + counts["false_positive"]
    new = len(set(record["ids"].values()) - set(record["checks"]) - set(reused))
    parts = [
        f"已修复 {counts['fixed']}",
        f"仍存在 {counts['open']}",
        f"待核实 {counts['unknown']}",
    ]
    if other:
        parts.append(f"已撤销或失效 {other}")
    if counts["regressed"]:
        parts.append(f"再次出现 {counts['regressed']}")
    parts.append(f"新发意见 {new}")
    return " · ".join(parts)
