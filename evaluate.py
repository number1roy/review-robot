"""Offline replay of synthetic model outputs through the production gate and renderer."""

from collections import Counter
import json
from pathlib import Path
from time import monotonic
from unittest.mock import patch

import agent
import review_memory
from test_automatic import snapshot
from test_v6 import finding, result

CASES = Path(__file__).with_name("evaluation.json")


def expected_comment(case):
    # These fixed expectations are independent of agent.render and its audit object.
    score = case["score"]
    total = "暂不评分" if score is None else f"{score}/100"
    grade = "1/3" if case["expect"] else "3/3"
    if score is None and not case.get("empty"):
        grade = "待核实"
    blocks = [
        f"""| 五维评分 | 权重 | 评级 |
|---|---:|---:|
| 范围与意图 | 15% | 3/3 |
| 正确性与安全 | 25% | {grade} |
| 验证覆盖 | 20% | 3/3 |
| 声明证据 | 30% | {'待核实' if case.get('skipped') else '3/3'} |
| 简洁性 | 10% | 3/3 |
| **综合** | | **{total}** |"""
    ]
    if case["expect"]:
        blocks.append("**扣分原因**\n- **正确性与安全**：invalid input")
    if score is None:
        gap = "正确性与安全：关联问题尚未核实"
        if case.get("skipped"):
            gap = f"声明证据：未完整核实变更及验收材料，无法判定证据是否缺失。\n- 有 {case['skipped']} 个文件未能读取。"
        elif case.get("partial"):
            gap = "关键证据不足，无法确定总分。"
        blocks.append("**待核实**\n- " + gap)
    if case.get("history"):
        labels = {"false_positive": "已撤销（原检视误报）", "fixed": "已修复"}
        blocks.append(
            "**历史问题复核**"
            + "".join(
                f"\n- R1-{i} {labels[v]} · kernel.py evidence"
                for i, v in enumerate(case["history"], 1)
            )
        )
    verdict = (
        "建议暂缓合入"
        if case["expect"]
        else ("需人工确认" if score is None else "建议合入")
    )
    return "\n\n".join([*blocks, f"**{verdict}**"])


def replay(case):
    name = case["case"]
    code = case["code"]
    data = snapshot({"kernel.py": code})
    data.update(head="a" * 40, command="review", skipped=case.get("skipped", 0))
    f = finding(
        title=name,
        root=name,
        line=len(code.splitlines()),
        code=code.splitlines()[-1],
        severity=case.get("severity", "P1"),
        value=case.get("value", "high"),
        introduced_by_pr=case.get("introduced", True),
    )
    if case.get("check"):
        f.update(
            verification="python",
            verification_required=True,
            arguments=json.dumps(
                dict(
                    op=case["check"],
                    basis="local signature",
                    symbol="f",
                    line=f["line"],
                )
            ),
        )
    a = result(*([] if case.get("empty") else [f] * case.get("repeat", 1)))
    a["partial"] = case.get("partial", False)
    if a["findings"]:
        a["ratings"][1].update(
            value="1", refs=["N1"], evidence="invalid input", details=["invalid input"]
        )
    history = {f"R1-{i}": status for i, status in enumerate(case.get("history", []), 1)}
    prior = dict(round=1, open={k: "P1 old" for k in history})
    if history:
        prior["first_seen"] = {k: ("a" if v=="false_positive" else "b") * 40 for k,v in history.items()}
        data["_original_line"] = lambda p, ref, line, number: line in {"old_guard()"}
    m = review_memory.Memory(None, prior, ephemeral=True)

    def invoke(prompt, path, schema):
        if schema == "verify.json":
            return dict(
                checks=[
                    dict(
                        id=k,
                        status=v,
                        evidence="kernel.py evidence",
                        local_relation="direct", chain="refuted" if v=="false_positive" else "direct",
                        citations=[dict(path="kernel.py",line=f["line"],code=f["code"])],
                        counterexample="checked call and signature", anchor_line=f["line"],
                        anchor_reason="call",anchor_role="cause",
                    )
                    for k, v in dict(history, N1=case.get("status", "unknown")).items()
                ]
            )
        if schema != "schema.json":
            raise ValueError(schema)
        return a

    token = review_memory.current.set(m)
    try:
        with (
            patch.object(agent, "invoke", invoke),
            patch.object(agent, "skill", return_value=""),
        ):
            body = agent.review(data)
    finally:
        review_memory.current.reset(token)
    ids = [x["title"] for x in m.inline_plan]
    refs = m.audit["rows"][1]["refs"]
    return dict(
        ids=ids,
        score=m.audit["points"],
        aligned=body == expected_comment(case)
        and all(
            x["issue"] == f"T2-{i}"
            and x["path"] == "kernel.py"
            and x["line"] == len(code.splitlines())
            and x["body"] == f"{f['severity']} · {name}\nbad input\n建议：change call"
            for i, x in enumerate(m.inline_plan, 1)
        )
        and refs == [x["issue"] for x in m.inline_plan]
        and len(m.result["open"]) == len(ids)
        and all(m.result["checks"][k]["status"] == v for k, v in history.items()),
    )


def evaluate(cases):
    start = monotonic()
    counts = Counter()
    failures = []
    for case in cases:
        a, b = replay(case), replay(case)
        expected = Counter(case["expect"])
        actual = Counter(a["ids"])
        tp = sum((expected & actual).values())
        counts["expected"] += sum(expected.values())
        counts["published"] += len(a["ids"])
        counts["matched"] += tp
        counts["duplicates"] += len(a["ids"]) - len(actual)
        counts["score_drift"] += int(a["score"] != b["score"])
        if case.get("severity", "P1") in ("P0", "P1"):
            counts["high_expected"] += sum(expected.values())
            counts["high_matched"] += tp
        if (
            a != b
            or a["score"] != case["score"]
            or expected != actual
            or not a["aligned"]
        ):
            failures.append(case["case"])

    def ratio(n, d):
        return counts[n] / counts[d] if counts[d] else None

    return dict(
        cases=len(cases),
        precision=ratio("matched", "published"),
        recall=ratio("matched", "expected"),
        high_recall=ratio("high_matched", "high_expected"),
        duplicate_rate=ratio("duplicates", "published"),
        score_drift=counts["score_drift"],
        elapsed_ms=round((monotonic() - start) * 1000),
        failures=failures,
    )


if __name__ == "__main__":
    report = evaluate(json.loads(CASES.read_text()))
    print(json.dumps(report, indent=2))
    raise SystemExit(int(bool(report["failures"]) or not report["cases"]))
