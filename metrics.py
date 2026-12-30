"""Read-only quality aggregates. Never print PR bodies or reviewer credentials."""

import argparse
import json
from collections import Counter
from pathlib import Path
import sqlite3


def aggregate(db, version=None):
    stats = Counter()
    prs = set()
    validators = {}
    grades = Counter()
    source = Counter()
    latency = []
    versions = Counter()
    stages = {}
    blocked = Counter()
    over = 0
    for (
        repo,
        n,
        raw,
        history,
        cmd,
        status,
    ) in db.execute("""SELECT t.repo,t.pr,m.data,t.review_json,t.cmd,t.status
        FROM telemetry m JOIN tasks t USING(repo,task_id) WHERE t.status IN ('done','failed')"""):
        a = json.loads(raw)
        release = a.get("version", "legacy")
        if version and release != version:
            continue
        for stage, values in a.get("stages", {}).items():
            stages.setdefault(stage, Counter()).update(values)
        over += int(a.get("over_token_budget", False))
        if a.get("blocked_stage"):
            blocked[f"{a['blocked_stage']}/{a['budget_reason']}"] += 1
        if status != "done":
            continue
        versions[release] += 1
        stats["calls"] += a.get("calls", 0)
        stats["cache_hits"] += a.get("cache_hits", 0)
        state = json.loads(history) if history else {}
        mode = a.get("effective_mode") or state.get("mode") or cmd
        if mode in ("review", "review fresh", "recheck") and (
            (history or a.get("coverage") == "D") and not a.get("focused")
        ):
            stats["full_reviews"] += 1
            stats["full_scores"] += int(state.get("score") is not None)
        if a.get("coverage"):
            grades[a["coverage"]] += 1
        info = a.get("source_coverage")
        if info and mode != "incremental":
            source["samples"] += 1
            for name in (
                "max_chars",
                "critical_chars",
                "expanded_chars",
                "caller_chars",
                "refill_chars",
                "reserve_used",
                "diff_read",
                "diff_missing",
                "evidence_total",
                "evidence_covered",
                "changed_files",
                "changed_full",
                "caller_sent_chars",
                "supplement_rounds",
                "sent_chars",
                "reads",
                "reused",
                "recovered_chars",
                "recovered_reads",
                "critical",
                "covered",
                "full_files",
                "fragments",
                "structured",
                "supplement_requested",
                "supplemented",
                "resolved",
            ):
                source[name] += info.get(name, 0)
        if not history:
            continue
        prs.add((repo, n))
        if "elapsed_ms" in a:
            latency.append(a["elapsed_ms"])
        stats["reviews"] += 1
        stats["scored"] += int(state.get("score") is not None and mode != "incremental")
        stats.update(a.get("counts", {}))
        for key in (
            "candidates",
            "independent",
            "reversed",
            "input_tokens",
            "output_tokens",
        ):
            stats[key] += a.get(key, 0)
        for rec in a.get("checks", []):
            stats["local_ms"] += rec["elapsed_ms"]
            if "executed" in rec:
                group = (
                    "candidate"
                    if rec["finding_id"].startswith(("N", "S"))
                    else (
                        "auto"
                        if rec["finding_id"] in ("auto", "parse", "path")
                        else "history"
                    )
                )
                key = group + "/" + rec["validator"]
                counter = validators.setdefault(key, Counter())
                counter["applicable"] += 1
                counter["executed"] += int(rec["executed"])
                counter["conclusive"] += int(rec["result"] in ("confirmed", "refuted"))
                counter["refuted"] += int(rec["result"] == "refuted")
            if rec["finding_id"].startswith(("N", "S")):
                stats["applicable"] += 1
                stats["conclusive"] += int(rec["result"] in ("confirmed", "refuted"))
        for item in state.get("checks", {}).values():
            stats["history_" + item["status"]] += 1

    def ratio(a, b):
        return round(a / b, 4) if b else None

    verified = sum(
        stats["history_" + s] for s in ("open", "fixed", "regressed", "false_positive")
    )
    return dict(
        counts=dict(stats),
        prs=len(prs),
        coverage=dict(grades),
        source_coverage=dict(
            totals=dict(source),
            character_utilization=ratio(source["sent_chars"], source["max_chars"]),
            critical_coverage=ratio(source["covered"], source["critical"]),
            diff_coverage=ratio(source["diff_read"], source["diff_read"] + source["diff_missing"]),
            evidence_coverage=ratio(source["evidence_covered"], source["evidence_total"]),
            full_text_coverage=ratio(source["changed_full"], source["changed_files"]),
            supplement_success=ratio(
                source["resolved"], source["supplement_requested"]
            ),
        ),
        validators=validators,
        versions=dict(versions),
        stages=stages,
        budget_blocked=blocked,
        over_token_budget=over,
        score_rate=ratio(stats["full_scores"], stats["full_reviews"]),
        duplicate_candidate_rate=ratio(stats["merged"], stats["candidates"]),
        tokens_per_review=ratio(
            stats["input_tokens"] + stats["output_tokens"], stats["reviews"]
        )
        if stats["input_tokens"]
        else None,
        p95_ms=sorted(latency)[(95 * len(latency) - 1) // 100] if latency else None,
        suppressed_rate=ratio(stats["low_value"], stats["candidates"]),
        local_coverage=ratio(stats["conclusive"], stats["applicable"]),
        independent_reversal=ratio(stats["reversed"], stats["independent"]),
        false_positive_rate=ratio(stats["history_false_positive"], verified),
        fixed_rate=ratio(
            stats["history_fixed"], verified - stats["history_false_positive"]
        ),
        findings_per_pr=ratio(stats["publish"], len(prs)),
        reported_tokens_per_finding=ratio(
            stats["input_tokens"] + stats["output_tokens"], stats["publish"]
        )
        if stats["input_tokens"]
        else None,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("database", type=Path)
    parser.add_argument("--version")
    args = parser.parse_args()
    db = sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True)
    print(json.dumps(aggregate(db, args.version), indent=2))
