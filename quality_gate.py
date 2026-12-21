"""Screen candidates, challenge conflicts in an isolated session, then reconcile scores."""

from collections import Counter
from pathlib import Path
import json
import re
import inline
from verification.evidence import digest

ROOT = Path(__file__).resolve().parent
LOW = {"comment_redundancy", "style", "formatting", "naming", "preference"}
CLOSED = {"fixed", "obsolete", "false_positive"}


def rules():
    folder = ROOT / "skills/review-quality-gate"
    return "\n".join(f.read_text() for f in sorted(folder.rglob("*.md")))


def filter_reason(f, opts, paths):
    if f.get("introduced_by_pr") is False:
        return "out_of_scope"
    if f["path"] and f["path"] not in paths:
        return "unverified_path"
    if not f["evidence"].strip() or not f["title"].strip():
        return "insufficient"
    impact = f.get("impact", "").strip()
    if (
        opts["gate_enabled"]
        and opts["suppress_low_value"]
        and (f.get("value") == "low" or (f.get("category") in LOW and not impact))
    ):
        return "low_value"
    if opts["require_material_impact"] and (not impact or not f.get("trigger", "").strip()):
        return "insufficient"


def verify(items, packet, records, invoke, path):
    if not items:
        return {}
    rule = (ROOT / "skills/review-verification/SKILL.md").read_text()
    prompt = rule + "\n" + json.dumps(dict(items=items, pr=packet, local=records), ensure_ascii=False)
    checks = invoke(prompt, path, "verify.json")["checks"]
    counts = Counter(c["id"] for c in checks)
    return {
        c["id"]: c
        for c in checks
        if c["id"] in items and counts[c["id"]] == 1 and c["evidence"].strip()
    }


def conflict(check):
    text = check.get("evidence", "")
    return (
        check["status"] == "open"
        and re.search("原判断错误|不构成|未发现违规|未发现违反|不作缺陷|已修复|原误报", text)
        or check["status"] in CLOSED
        and re.search("仍存在|尚未修复|无法确认", text)
    )


def grade(answer, refs, checks, blocked, known=None):
    used = set()
    for row in answer.get("ratings", []):
        if row["value"] not in ("0", "1", "2"):
            row.update(refs=[], details=[])
            continue
        keys = row.get("refs", [])
        valid = []
        for key in keys:
            ident = refs.get(
                key, key if key in checks and checks[key]["status"] in ("open", "regressed") else None
            )
            if ident and ident not in used:
                valid.append(ident)
                used.add(ident)
        if any(key not in refs and key not in checks and key not in (known or {}) for key in keys):
            row.update(value="unknown", evidence="问题编号无效", details=[], refs=[])
        elif any(key in checks and checks[key]["status"] == "unknown" for key in keys):
            row.update(value="unknown", evidence="关联问题尚未核实", details=[], refs=[])
        elif keys and not valid:
            row.update(value="3", evidence="", details=[], refs=[])
        elif not row.get("evidence", "").strip() or (keys and len(keys) != len(valid)):
            # Mixed causes cannot be prorated safely.
            row.update(value="unknown", evidence="需重新核对有效扣分依据", details=[], refs=[])
        elif not keys and (not row.get("details") or row["evidence"] in blocked):
            row.update(value="unknown", evidence="缺少独立扣分依据", details=[], refs=[])
        else:
            row["refs"] = valid


def apply(answer, data, previous, engine, invoke, path, packet, operators):
    opts = engine.opts
    findings = answer.get("findings", [])
    checks = answer.get("followup", [])
    old = previous.get("open", {})
    # Legacy V5 fixtures have no structured policy fields.
    if not isinstance(findings, list):
        raise ValueError("missing findings")
    if any(not isinstance(f, dict) or "category" not in f for f in findings):
        if any(isinstance(f, dict) and "category" in f for f in findings):
            raise ValueError("mixed finding schemas")
        return
    counts = Counter(c["id"] for c in checks)
    history = {c["id"]: c for c in checks if c["id"] in old and counts[c["id"]] == 1}
    candidates = {}
    decisions = {}
    challenge = {}
    roots = {}
    if data.get("command") == "review fresh":
        history = {}
    else:
        for key, text in old.items():
            c = history.get(key)
            if opts["independent_verification"] and (
                not c
                or conflict(c)
                or c["status"] in CLOSED
                or (c["status"] in ("unknown", "open") and re.search(r"\bP[01]\b", text))
            ):
                challenge[key] = {"prior_issue": text}
    paths = {x["path"] for x in data.get("files", [])}
    index = {x["path"]: inline.additions(x["diff"]) for x in data.get("files", [])}
    for i, f in sorted(enumerate(findings, 1), key=lambda pair: pair[1]["severity"]):
        key = "N" + str(i)
        reason = filter_reason(f, opts, paths)
        if reason:
            decisions[key] = reason
            continue
        # Cross-file merging requires an explicit common owner in the changed set.
        owner = f["root"].partition("::")[0]
        root = digest([owner if owner in paths else f["path"], f["category"], f["root"] or f["title"]])
        # Never fold a higher-severity observation into a lower-severity one.
        if (
            root in roots
            and opts["merge_duplicate_findings"]
            and candidates[roots[root]][0]["severity"] <= f["severity"]
        ):
            decisions[key] = "merged:" + roots[root]
            continue
        roots[root] = key
        candidates[key] = (f, root)
        result = None
        if f["verification"] != "none":
            try:
                req = json.loads(f["arguments"])
                if (
                    not isinstance(req, dict)
                    or not req.get("basis")
                    or (f["verification"] == "operator" and not operators)
                ):
                    raise ValueError("no basis")
                req.update(path=f["path"], validator=f["verification"])
                result = engine.run(key, req)["result"]
            except (ValueError, TypeError):
                result = "inconclusive"
        if (
            f["severity"] in opts["verify_severities"]
            or f["severity"] in ("P0", "P1")
            or f["design_conflict"]
            or f["complex"]
            or result is not None
            or f["side"] == "new"
            and not inline.anchor(index, f)
        ):
            challenge[key] = f
    verdicts = {}
    if opts["independent_verification"] and challenge:
        try:
            verdicts = verify(challenge, packet, engine.records, invoke, path)
        except (ValueError, KeyError, RuntimeError, OSError, TimeoutError) as exc:
            import agent

            if isinstance(exc, agent.RateLimited):
                raise
    for key in old:
        if key in challenge:
            history[key] = verdicts.get(
                key, dict(id=key, status="unknown", evidence="独立核实证据不足")
            )
        c = history.setdefault(key, dict(id=key, status="unknown", evidence="缺少复核证据"))
        if (
            conflict(c)
            or not c["evidence"].strip()
            or (not opts["allow_false_positive"] and c["status"] == "false_positive")
        ):
            c["status"] = "unknown"
    kept = []
    refs = {}
    result_roots = {}
    previous_roots = previous.get("roots", {})
    archived = previous.get("archive", {})
    regressions = {}
    pending = [
        f["path"] + " 高风险意见证据不足"
        for idx, f in enumerate(findings, 1)
        if decisions.get("N" + str(idx)) in ("insufficient", "unverified_path")
        and f["severity"] in ("P0", "P1")
    ]
    for key, (f, root) in candidates.items():
        v = verdicts.get(key)
        local = next((e["result"] for e in engine.records if e["finding_id"] == key), None)
        if key in challenge and (not v or v["status"] != "open" or conflict(v) or local == "refuted"):
            decisions[key] = (
                "refuted"
                if v and v["status"] == "false_positive" and local != "confirmed"
                else "unverified"
            )
            if decisions[key] == "unverified" and f["severity"] in ("P0", "P1"):
                pending.append(f["path"] + " 相关高风险判断缺少一致证据")
            continue
        match = previous_roots.get(root)
        if not match:
            for k, a in previous.get("anchors", {}).items():
                if len(a) >= 4 and a[0] == f["path"] and a[2:4] == [f["code"].strip(), f["title"]]:
                    match = k
                    break
        if match in old:
            if match in history and history[match]["status"] in CLOSED:
                decisions[key] = "unverified"
                history[match] = dict(id=match, status="unknown", evidence="本轮候选与复核结论冲突")
                pending.append("历史复核与新增问题证据不一致")
                continue
            history[match] = dict(id=match, status="open", evidence=f["evidence"])
            decisions[key] = "existing:" + match
            refs[key] = match
            continue
        idx = len(kept) + 1
        if match in archived and archived[match]["status"] == "fixed":
            regressions[str(idx)] = match
        kept.append(f)
        refs[key] = "N" + str(idx)
        result_roots[str(idx)] = root
        decisions[key] = "publish"
    for key, val in decisions.items():
        if val.startswith("merged:") and val[7:] in refs:
            refs[key] = refs[val[7:]]
    if (
        any(c["status"] == "unknown" and re.search(r"\bP[01]\b", old[k]) for k, c in history.items())
        and data.get("command") != "review fresh"
    ):
        pending.append("部分历史高风险项未能独立核实")
    if pending:
        answer.update(partial=True, gap="；".join(pending[:3]))
    if findings or old or any("refs" in x for x in answer.get("ratings", [])):
        grade(
            answer,
            refs,
            history,
            {f["evidence"] for j, f in enumerate(findings, 1) if "N" + str(j) not in refs},
            decisions,
        )
        if (
            not kept
            and not any(c["status"] in ("open", "regressed") for c in history.values())
            and answer.get("recommendation") in ("建议暂缓合入", "建议修改后复检")
        ):
            answer["recommendation"] = "需人工确认"
    answer.update(
        findings=kept, followup=list(history.values()), roots=result_roots, regressions=regressions
    )
    data["_quality"] = dict(
        decisions=decisions if opts["record_suppressed_findings"] else {},
        counts=dict(Counter(s.split(":")[0] for s in decisions.values())),
        candidates=len(findings),
        independent=sum(v["status"] != "unknown" for v in verdicts.values()),
        screening=[
            dict(
                id="N" + str(j),
                category=f["category"],
                severity=f["severity"],
                path=f["path"],
                line=f["line"],
                title=f["title"][:140],
                decision=decisions["N" + str(j)],
            )
            for j, f in enumerate(findings, 1)
        ]
        if opts["record_suppressed_findings"]
        else [],
        reversed=sum(v["status"] == "false_positive" for v in verdicts.values()),
        checks=engine.records,
    )
