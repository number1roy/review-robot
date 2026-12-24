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
    m = review_memory.Memory(None, prior, ephemeral=True)

    def invoke(prompt, path, schema):
        if schema == "verify.json":
            return dict(
                checks=[
                    dict(
                        id=k,
                        status=v,
                        evidence="kernel.py evidence",
                        local_relation="direct",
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
            agent.review(data)
    finally:
        review_memory.current.reset(token)
    ids = [x["title"] for x in m.inline_plan]
    refs = m.audit["rows"][1]["refs"]
    return dict(
        ids=ids,
        score=m.audit["points"],
        aligned=refs == [x["issue"] for x in m.inline_plan]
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
