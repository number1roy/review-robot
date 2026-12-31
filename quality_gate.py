"""Screen candidates, challenge conflicts in an isolated session, then reconcile scores."""

from collections import Counter
from pathlib import Path
import json
import subprocess
import re
import inline
import planning
import adjudication
import citations as sources
import efficiency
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
    if opts["require_material_impact"] and (
        not impact or not f.get("trigger", "").strip()
    ):
        return "insufficient"


def verification_packet(data, packet, items, limit):
    """Rehydrate module-only evidence for challenges within the remaining budget."""
    if not packet.get("module_only") and not data.get("_sync") and "contract_evidence" not in packet:
        return packet
    selected = {v.get("path") for v in items.values()}
    selected.update(data.get("_sync", {}).get("history", ()))
    selected.update(v["original_anchor"][0] for v in items.values() if v.get("original_anchor"))
    selected.update(p for v in items.values() for p in v.get("test_candidates", []))
    selected.update(r["path"] for m in packet.get("modules", []) for r in m.get("findings", []))
    ctx = dict(packet.get("context", {}), head={}, before={}, fragments=[])
    out = dict(packet, context=ctx, files=[], modules=[
        {k:v for k,v in m.items() if k not in ("findings", "paths")} for m in packet["modules"]])
    out.pop("module_only", None)
    out["omitted_for_verification"] = [f["path"] for f in data["files"]]
    wire = dict(out)
    sources.label(wire)
    left = limit - len(json.dumps(wire, ensure_ascii=False).encode())

    def delivered_size(rows):
        # Price the wire copy, keep original records for deduplication.
        batch = dict(head=out.get("head"), supplement=rows)
        sources.label(batch)
        return len(json.dumps(batch["supplement"], ensure_ascii=False).encode())

    if data.get("_doc_evidence") and any(k.startswith("G") for k in items):
        # The main pass may have trimmed whole definitions. Restore them before
        # unrelated diffs, charging the verification packet separately.
        out["supplement"] = list(packet.get("supplement", []))
        for row in data["_doc_evidence"]:
            if row.get("ref") != packet.get("head") or any(
                    (r["path"],r["start"],r["text"]) == (row["path"],row["start"],row["text"])
                    for r in out["supplement"]):
                continue
            cost = delivered_size([row])
            if cost <= left:
                out["supplement"].append(row)
                left -= cost
    groups = {}
    for r in data["context"].get("fragments", []):
        groups.setdefault(r["path"], []).append(r)
    stages = []
    for f in data["files"]:
        p = f["path"]
        sync = data.get("_sync")
        if sync and p not in selected and p not in sync["visible"]:
            continue
        rank = 0 if p in selected else 2 if planning.module(p) in ("framework","operator") else 4
        if sync and p in sync["history"]:
            rank = -2
        stages.append((rank, p, "diff", f))
        if p in groups:
            stages.append((rank+1, p, "fragments", groups[p]))
        elif p in data["context"].get("head", {}) and not f.get("created"):
            stages.append((rank+1, p, "head", data["context"]["head"][p]))
    for _, p, kind, value in sorted(stages, key=lambda stage: stage[:2]):
        size = delivered_size(value) if kind == "fragments" else len(json.dumps(value, ensure_ascii=False).encode())
        cost = size + len(p.encode()) + 12
        if cost > left:
            if kind == "fragments" and "contract_evidence" in packet:
                # Preserve individual functions if the entire file group cannot fit.
                anchors = [r["start"] for r in packet["contract_evidence"]
                           if r["path"] == p and r.get("role") == "constraint"]
                def priority(row):
                    first = row["start"]
                    linked = any(first <= n < first + len(row["text"].splitlines()) for n in anchors)
                    return (row["side"] != "head", not linked, -len(row["text"]))
                for row in sorted(value, key=priority):
                    size = delivered_size([row])
                    if size <= left:
                        ctx["fragments"].append(row)
                        left -= size
            continue
        if kind == "diff":
            out["files"].append(value)
            out["omitted_for_verification"].remove(p)
        elif kind == "fragments":
            ctx[kind].extend(value)
        else:
            ctx[kind][p] = value
        left -= cost
    return out


def verify(items, packet, records, invoke, path):
    if not items:
        return {}
    rule = (ROOT / "skills/review-verification/SKILL.md").read_text()
    schema = "verify.json"
    if packet.get("file_scope", {}).get("docs_only") and any(k.startswith("G") for k in items):
        rule += ("参数表删减不证明整篇文档遗漏。判断使用限制丢失前核查 scope=document 和其他段落，"
                 "若同页其他位置有等价规则，不按缺陷扣分。无法确认全文遗漏时不能发布遗漏意见。")
        rule += ("\n纯文档变更须按 gap 涉及的可观察行为核实。逐条对照源码、PR 测试报告和变更文档，"
                 "同一运行时代码上的实测可支持覆盖到的行为，不能仅因缺少全部实现判为未知。"
                 "检查提交适用性、输入、实际结果和反例，不得用计划、泛泛自述或历史结果外推。"
                 "未覆盖的关键边界或存在矛盾仍须 unknown。evidence 只陈述此缺口的核实依据，"
                 "与该缺口无关的范围说明放在 counterexample，不把静态核对写成实测。")
    if any(v.get("require_citation") for v in items.values()):
        rule += ("\n对 require_citation 的 G 项，主检视措辞含歧义。逐项检查 gap 的具体契约及反证。"
                 "判断证据是否支持结论，仍有重要疑问时返回 unknown。仅独立核实充分时返回 resolved，"
                 "在 citations 逐字引用当前源码的相关完整行，evidence 正面说明依据。")
    if any(v.get("reported_line") for v in items.values()):
        rule += ("\nreported_line 为初始误报行号。独立检查修正后的 proposal 是否支持结论，"
                 "resolved 必须在 citations 中逐字引用该行，并核实整个 gap。")
    if packet.get("retry_sources"):
        rule += ("\nprevious 是上轮疑点，不是结论。结合补充源码独立复核整个 gap，不能只检查新增摘录。"
                 "仅在所有关键疑点消除后返回 resolved，逐字引用 proposal 路径的依据和 retry_sources "
                 "所列新增片段的相关完整行。材料不足仍返回 unknown。")
    if "contract_evidence" in packet and any(k.startswith("S") for k in items):
        schema = "contract_verify.json"
        rule += ("\n独立核实每项。S 与 N 若为同一原因、相同触发和同一修复，S 的 same_as 填对应 N 编号，"
                 "即使措辞或等级不同。其余填空串。相同行的不同触发条件分开保留。"
                 "contract_evidence 中 ref 等于 head 的正文是当前源码，start 是原文件行号。"
                 "对跨文件问题逐项引用最少充分证据，每条引文均须逐字对应原文。")
    packet = dict(packet)
    sources.label(packet)
    rule += ("comparison 只填 research 中用于分支对照的片段 id 和逐字完整单行 quote，"
             "未用分支对照时填空数组。判断依赖目标分支时必须提供对应 base 证据。"
             "调查意见仅是线索，若有冲突必须在 counterexample 给出排除冲突的具体证据，否则 unknown。"
             "确认缺陷前主动检查上游保护、下游转换、等价测试和版本适用性。")
    rule += sources.RULE + (
        "G 项必须逐条检查 proposal.claims 和原始缺口，遗漏关键行为时返回 unknown。"
        "resolved 的每个子结论至少有一条 required 引文，supports 填支持的子结论编号数组（从 1 开始）。"
        "必要链路均标 required。仅重复佐证可标 supporting，排除的反例标 counterexample，"
        "未排除的冲突标 conflict 并返回 unknown。其他类型事项的引文均标 required，supports 留空数组。"
    )
    prompt = (
        rule
        + "\n"
        + json.dumps(dict(items=items, pr=packet, local=records), ensure_ascii=False)
    )
    checks = invoke(prompt, path, schema)["checks"]
    if packet.get("research") or any(c.get("comparison") for c in checks):
        import investigation
        for check in checks:
            investigation.validate_comparison(check,packet)
    sources.resolve_checks(packet, checks)
    if packet.get("file_scope", {}).get("docs_only") and not packet.get("retry_sources"):
        for check in checks:
            item = items.get(check["id"], {})
            if ((item.get("require_citation") and not item.get("reported_line") and check["status"] == "resolved")
                    or (check["id"].startswith("N") and check["status"] == "open")):
                # Correct only supporting Python citations. The changed doc
                # line and the inline comment anchor must remain untouched.
                citations = locate_document_block(check.get("citations", []), packet)
                check["citations"] = [planning.relocated_source(c, packet) or c for c in citations]
    if "contract_evidence" in packet:
        for check in checks:
            if check.get("status") == "open" and check["id"].startswith(("N","S")):
                check["citations"] = locate_quotes(check.get("citations", []), packet)
    counts = Counter(c["id"] for c in checks)
    return {
        c["id"]: c
        for c in checks
        if c["id"] in items
        and counts[c["id"]] == 1
        and c["evidence"].strip()
        and (c["id"].startswith("G") or c["status"] != "resolved")
    }


def locate_document_block(rows, packet):
    """Correct a shared counting offset only for a unique contiguous verbatim block."""
    import source_budget
    result = list(rows)
    start = 0
    while start < len(rows):
        end = start + 1
        first = rows[start]
        while (end < len(rows) and rows[end]["path"] == first["path"]
               and rows[end]["line"] == first["line"] + end - start):
            end += 1
        codes = [r["code"].strip() for r in rows[start:end]]
        if (len(codes) >= 2 and min(map(len, codes)) >= 8 and max(map(len, codes)) >= 24
                and first["line"] > 0 and not proof(dict(citations=rows[start:end]), packet)):
            hits = set()
            for part in packet.get("supplement", []):
                if (not packet.get("head") or part.get("ref") != packet["head"]
                        or part.get("path") != first["path"] or part.get("side") != "head"):
                    continue
                lines = [s.strip() for s in source_budget.physical_lines(part["text"])]
                for i, text in enumerate(lines):
                    if text == codes[0] and lines[i:i+len(codes)] == codes:
                        hits.add(i + part["start"])
            if len(hits) == 1:
                delta = hits.pop() - first["line"]
                if abs(delta) <= 16:
                    result[start:end] = [dict(r, line=r["line"]+delta) for r in rows[start:end]]
        start = end
    return result


def retry_document_gaps(data, packet, proposals, verdicts, opts, invoke, path):
    """One new-evidence pass. Keep the original unknown unless the new proof holds."""
    import agent
    stats = agent.usage.get()
    fetch = data.get("_document_gaps")
    reserve = max(60000, (stats or {}).get("verify_reserve", 0))
    if not (fetch and opts.get("doc_gap_retry") and packet.get("file_scope", {}).get("docs_only")
            and packet.get("head") and efficiency.available(stats, 1, "verify", reserve)):
        return
    items = {k: dict(v, previous=verdicts[k], require_citation=True)
             for k, v in proposals.items() if verdicts.get(k, {}).get("status") == "unknown"}
    if not items:
        return
    query = " ".join(v["previous"].get(field, "") for v in items.values()
                     for field in ("evidence", "counterexample"))
    prior = packet.get("supplement", [])
    extra = [r for r in fetch(query, exclude=prior)
             if r.get("ref") == packet["head"] and r.get("side") == "head" and r not in prior]
    if not extra:
        return
    fresh = dict(head=packet["head"], files=[], supplement=extra)
    # Keep the change, PR description and prior sources. Drop unrelated module summaries.
    chosen = {v["proposal"]["path"] for v in items.values()}
    chosen.update(c["path"] for v in items.values() for c in proof(v["previous"], packet))
    retry = dict(packet, supplement=extra + prior, modules=[],
                 retry_sources=[(r["path"], r["start"]) for r in extra])
    retry["files"] = [f for f in packet["files"] if f["path"] in chosen]
    retry["omitted_for_verification"] = list(packet.get("omitted_for_verification", [])) + [
        f["path"] for f in packet["files"] if f["path"] not in chosen]
    ctx = packet.get("context", {})
    retry["context"] = dict(head={p:t for p,t in ctx.get("head", {}).items() if p in chosen},
                            contracts=ctx.get("contracts", []),
                            fragments=[r for r in ctx.get("fragments", []) if r["path"] in chosen])
    if any(not planning.supplied_line(v["proposal"], retry) for v in items.values()):
        return

    def bounded(prompt, path, schema):
        estimate = (len(prompt.encode()) + 1) // 2
        if estimate > opts["session_input_limit"] or not efficiency.available(stats, 1, "verify", estimate + reserve):
            return {"checks": []}
        return invoke(prompt, path, schema)

    result = verify(items, retry, [], bounded, path)
    accepted = {}
    for key, check in result.items():
        if (verified_gap(items[key], check, retry)
                and any(not planning.supplied_line(c, packet) for c in proof(check, fresh) if c.get("role","required") == "required")):
            accepted[key] = dict(check, previous=items[key]["previous"])
    if accepted:
        verdicts.update(accepted)
        packet["supplement"] = retry["supplement"]


def proof(check, packet):
    """Keep only citations delivered at the reviewed revision."""
    return [r for r in check.get("citations", []) if planning.valid_resolution(
        dict(r, status="resolved", reason="ok", conclusion="ok"), packet)]


def verified_gap(item, verdict, packet):
    if not verdict or verdict["status"] != "resolved" or not planning.coherent(verdict["evidence"]):
        return False
    if "claims" in item.get("proposal", {}) and sources.outcome(item, verdict, packet):
        return False
    if not item.get("require_citation"):
        return True
    citations = verdict.get("citations", [])
    if "claims" in item["proposal"]:
        citations = [r for r in citations if r.get("role") != "supporting"]
        verdict = dict(verdict, citations=citations)
    if item.get("reported_line") and not any(
            c["path"] == item["proposal"]["path"] and c["line"] == item["proposal"]["line"]
            and c["code"].strip() == item["proposal"]["code"].strip() for c in citations):
        return False
    return bool(citations and len(proof(verdict, packet)) == len(citations)
                and any(c["path"] == item["proposal"]["path"] for c in citations))


def locate_quotes(rows, packet):
    """A consecutive block can establish a shared offset with stronger evidence."""
    result = [locate_quote(c, packet) for c in rows]
    if not packet.get("head"):
        return result
    for i in range(1, len(rows)):
        a, b = rows[i-1:i+1]
        if (a["path"] != b["path"] or a["line"] < 1 or b["line"] != a["line"] + 1
                or min(len(c["code"].strip()) for c in (a,b)) < 16
                or proof(dict(citations=[a,b]), packet)):
            continue
        def offsets(c):
            nearby = [dict(c,line=c["line"]+d) for d in range(-3,4)]
            return {r["line"] - c["line"] for r in proof(dict(citations=nearby),packet)}
        left, right = offsets(a), offsets(b)
        if len(left) == 1 and left == right:
            delta = next(iter(left))
            result[i-1:i+1] = [dict(c,line=c["line"]+delta) for c in (a,b)]
    return result


def locate_quote(row, packet):
    """Correct a one-line counting error only for a locally unique verbatim quote."""
    line = row.get("line")
    if (type(line) != int or line < 1 or not packet.get("head")
            or len(row.get("code", "").strip()) < 16 or proof(dict(citations=[row]), packet)):
        return row
    nearby = [dict(row, line=n) for n in range(max(1, line-3), line+4) if n != line]
    hits = proof(dict(citations=nearby), packet)
    return hits[0] if len(hits) == 1 and abs(hits[0]["line"] - line) == 1 else row


def same_contract_issue(key, other, verdicts, candidates):
    """Only combine independently supported pairs across readers."""
    source, main = (key, other) if key.startswith("S") else (other, key)
    if source.startswith("S") and main.startswith("S"):
        target = verdicts.get(source, {}).get("same_as", "")
        return (target.startswith("N") and target in candidates
                and same_contract_issue(source, target, verdicts, candidates)
                and same_contract_issue(main, target, verdicts, candidates))
    if not (source.startswith("S") and main.startswith("N")):
        return False
    a, b = verdicts.get(source, {}), verdicts.get(main, {})
    if a.get("same_as") != main or a.get("status") != "open" or b.get("status") != "open":
        return False
    path = candidates[key][0]["path"]
    if not path or path != candidates[other][0]["path"]:
        return False
    def cited(v):
        return {(c["line"], c["code"].strip()) for c in v.get("citations", []) if c["path"] == path}
    return bool(cited(a) & cited(b))


def challenge_result(f, check, packet):
    if not check or check["status"] not in ("open", "false_positive"):
        return check
    links = proof(check, packet)
    paths = {r["path"] for r in links}
    chain = check.get("chain")
    counter = check.get("counterexample", "")
    if check["status"] == "open" and "contract_evidence" in packet:
        # A missing assertion in a test is distinct from an unverified claim.
        counter = re.sub(r"((?:测试|模拟函数|mock|桩函数)(?:也|并)?)未验证(?=实参|参数|传参|返回值)",
                         r"\1未断言", counter, flags=re.I)
    if (not planning.coherent(counter)
            or chain not in (("refuted",) if check["status"] == "false_positive" else ("direct", "cross_file", "advice"))
            or check["status"] == "open" and f["path"] and f["path"] not in paths
            or not paths or len(links) != len(check.get("citations", []))
            or chain == "cross_file" and len(paths) < 2):
        return dict(check, status="unknown", evidence="调用链或反证引用不完整")
    if chain == "advice":
        f.update(severity="P3", category="suggestion")
    return check


def related_tests(text, anchor, files):
    """Find candidate test moves across paths, never treat a match as a proof."""
    tokens = set(re.findall(r"[a-z][a-z0-9_]{3,}", (text + " " + (anchor or [""])[0]).lower()))
    tokens -= {"tests", "test", "kernel", "input", "output"}
    hits = []
    for f in files:
        if planning.module(f["path"]) != "tests":
            continue
        source = (f["path"] + " " + f["diff"]).lower()
        score = sum(word in source for word in tokens)
        if score or f.get("created"):
            hits.append((-score, f["path"]))
    return [p for _, p in sorted(hits)[:8]]


def provenance(key, previous):
    origin = previous.get("origins", {}).get(key)
    return previous.get("first_seen", {}).get(key) or (origin[1] if origin else None)


def reconcile_history(key, check, previous, data, packet):
    """Current protection alone cannot prove when the defect was removed."""
    if check["status"] not in {"fixed", "partially_fixed", "false_positive"}:
        return check
    original = provenance(key, previous)
    if not re.fullmatch("[a-f0-9]{40}", packet.get("head", "")) and "chain" not in check:
        return check  # pre-upgrade offline record
    current = data["head"]
    citations = proof(check, packet)
    outcome = check["status"]
    states = []
    read = data.get("_original_line")
    for row in citations:
        path, code = row["path"], row["code"].strip()
        if not original:
            continue
        if original == current:
            states.append(True)
        elif read:
            present = read(path, original, code, row["line"])
            if present is not None:
                states.append(present)
                continue
            # A new test file may have no original blob. Only a complete
            # prior manifest on the identical base can prove its addition.
            if (previous.get("head") == original and previous.get("diff_hashes")
                    and previous.get("base") and previous["base"] == data.get("snapshot", {}).get("base")
                    and path not in previous["diff_hashes"] and any(
                        f["path"] == path and f.get("created") for f in data["files"])):
                states.append(False)
    if citations and len(citations) == len(check.get("citations", [])):
        if outcome == "false_positive" and len(states) == len(citations) and all(states):
            return check
        if outcome != "false_positive" and False in states:
            return check
    return dict(check, status="unknown", evidence="无法证明修复发生在原检视之后或保护逻辑原已存在")


def conflict(check):
    text = check.get("evidence", "")
    return (
        check["status"] == "open"
        and re.search(
            "原判断错误|不构成|未发现违规|未发现违反|不作缺陷|已修复|原误报", text
        )
        or check["status"] in CLOSED
        and re.search("仍存在|尚未修复|无法确认", text)
    )


def grade(answer, refs, checks, blocked, known=None):
    used = set()

    def unresolved(key):
        decision = (known or {}).get(key, "")
        if decision.startswith("merged:"):
            decision = known.get(decision[7:], "")
        return decision in {"insufficient", "unverified_path", "unverified"}

    for index, row in enumerate(answer.get("ratings", [])):
        if row["value"] not in ("0", "1", "2"):
            row.update(refs=[], details=[])
            continue
        keys = row.get("refs", [])
        valid = []
        active = []
        distinct = set()
        for key in keys:
            ident = refs.get(
                key,
                key
                if key in checks and checks[key]["status"] in ("open", "regressed", "partially_fixed")
                else None,
            )
            distinct.add(ident or key)
            if ident and ident not in active:
                active.append(ident)
                if ident not in used:
                    valid.append(ident)

        if any(
            key.startswith("S")
            or (key not in refs and key not in checks and key not in (known or {}))
            for key in keys
        ):
            row.update(value="unknown", evidence="问题编号无效", details=[], refs=[])
        elif any(
            unresolved(key) or (key in checks and checks[key]["status"] == "unknown")
            for key in keys
        ):
            row.update(
                value="unknown", evidence="关联问题尚未核实", details=[], refs=[]
            )
        elif index == 3 and distinct & used:
            # Keep shared links until the verified deduction has an owner.
            row["refs"] = active
            used.update(active)
            answer["_shared_claim"] = True
        elif keys and not valid:
            row.update(value="3", evidence="", details=[], refs=[])
        elif not row.get("evidence", "").strip() or (
            keys and len(distinct) != len(valid)
        ):
            # Mixed causes cannot be prorated safely.
            row.update(
                value="unknown", evidence="需重新核对有效扣分依据", details=[], refs=[]
            )
        elif not keys and (not row.get("details") or row["evidence"] in blocked):
            row.update(
                value="unknown", evidence="缺少独立扣分依据", details=[], refs=[]
            )
        else:
            row["refs"] = valid
            used.update(valid)


def allocate(rows, categories):
    """Keep one primary owner. Never invent a score for mixed causes."""
    changes = []
    if len(rows) != 5:
        return changes
    for pos, row in enumerate(rows):
        refs = row.get("refs", [])
        if not refs or row["value"] not in ("0", "1", "2"):
            continue
        kinds = {categories.get(k) for k in refs}
        if kinds == {"suggestion"}:
            row.update(value="3", refs=[], evidence="", details=[])
            changes.append([pos, "advice"])
        elif "suggestion" in kinds or (pos != 2 and "test_gap" in kinds):
            if kinds == {"test_gap"} and rows[2]["value"] == "3":
                rows[2].update(row)
                row.update(value="3", refs=[], evidence="", details=[])
                changes.append([pos, "validation"])
            else:
                row.update(value="unknown", refs=[], evidence="多个扣分原因须分维度重新核定", details=[])
                changes.append([pos, "mixed"])
    return changes


def identity(f, index, hunks):
    """Use evidence independent of the model's free-form root description."""
    line = inline.anchor(index, f)
    if not line:
        return None
    fields = ("path", "code", "title", "category", "trigger", "impact", "evidence")
    evidence = digest([f[k].strip() for k in fields])
    # Only accept a move when the complete hunk around a unique added line survived.
    move = None
    if list(index[f["path"]].values()).count(f["code"].strip()) == 1:
        move = hunks.get((f["path"], line))
    return dict(line=line, evidence=evidence, move=move)


def historical_match(f, sig, previous, old, files):
    if not sig:
        return None
    matches = []
    for key, anchor in previous.get("anchors", {}).items():
        if key not in old or len(anchor) < 4 or anchor[0] != f["path"]:
            continue
        prior = previous.get("signatures", {}).get(key)
        if prior:
            if prior["evidence"] == sig["evidence"] and (
                prior["line"] == sig["line"]
                or (sig["move"] and prior.get("move") == sig["move"])
            ):
                matches.append(key)
        elif anchor == [f["path"], sig["line"], f["code"].strip(), f["title"].strip()]:
            # Older releases stored only the rendered issue and exact anchor.
            texts, _ = inline.prepare(files, [f])
            if texts and texts[0] == old[key]:
                matches.append(key)
    return matches[0] if len(matches) == 1 else None


def apply(
    answer,
    data,
    previous,
    engine,
    invoke,
    path,
    packet,
    operators,
    protected=None,
    proposals=None,
):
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
    challenge = dict(proposals or {})
    protected = protected or {}

    def candidate_id(i):
        return protected.get(i, f"N{i}")

    anchors = {}
    roots = {}
    if data.get("command") == "review fresh":
        history = {}
    else:
        for key, text in old.items():
            c = history.get(key)
            if (
                not c
                or conflict(c)
                or c["status"] in CLOSED
                or c["status"] in ("regressed", "partially_fixed")
                or (
                    c["status"] in ("unknown", "open") and re.search(r"\bP[01]\b", text)
                )
            ):
                challenge[key] = {"prior_issue": text, "origin_head": provenance(key, previous),
                                  "original_anchor": previous.get("anchors", {}).get(key),
                                  "test_candidates": related_tests(text, previous.get("anchors", {}).get(key),
                                                                   data.get("files", []))}
    paths = {x["path"] for x in data.get("files", [])}
    if data.get("_sync"):
        paths &= data["_sync"]["visible"]
    index = {x["path"]: inline.additions(x["diff"]) for x in data.get("files", [])}
    hunks = {}
    if findings:
        for file in data.get("files", []):
            for hunk in re.split(r"(?m)(?=^@@ )", file["diff"]):
                if not hunk.startswith("@@ "):
                    continue
                stamp = digest(hunk.partition("@@ ")[2].partition("@@")[2])
                for line in inline.additions(hunk):
                    hunks[file["path"], line] = stamp
    previous_roots = previous.get("roots", {})
    adjustments = {}
    meta = data.get("snapshot", {})
    language_task = re.search(
        r"(?i)语法|英文(?:文档|资料|质量)|grammar|proofread|English (?:docs|documentation)",
        meta.get("title", ""),
    )
    for i, f in enumerate(findings, 1):
        if (
            not f.get("introduced_by_pr")
            or f.get("side") != "new"
            or not f.get("code", "").strip()
            or index.get(f["path"], {}).get(f["line"], "").strip() != f["code"].strip()
        ):
            continue
        if (
            f["category"] == "example_coverage"
            and "examples" in Path(f["path"]).parts
            and f["severity"] == "P2"
        ):
            adjustments[candidate_id(i)] = "example_coverage:P2->P3"
            f["severity"] = "P3"
        if (
            language_task
            and f["category"] == "grammar"
            and f["path"].lower().endswith((".md", ".rst"))
            and f.get("value") == "low"
            and f["severity"] == "P3"
            and f.get("impact")
            and f.get("trigger")
            and f.get("fix", "").strip()
            and f["fix"].strip() != f["code"].strip()
        ):
            adjustments[candidate_id(i)] = "grammar:low->medium"
            f["value"] = "medium"
    for i, f in sorted(enumerate(findings, 1), key=lambda pair: pair[1]["severity"]):
        key = candidate_id(i)
        reason = filter_reason(f, opts, paths)
        if i in protected:
            challenge[key] = f
        if reason:
            decisions[key] = reason
            continue
        # Cross-file merging requires an explicit common owner in the changed set.
        owner = f["root"].partition("::")[0]
        base = [
            owner if owner in paths else f["path"],
            f["category"],
            f["root"] or f["title"],
        ]
        sig = identity(f, index, hunks)
        root = digest(
            [*base, f["trigger"].strip(), f["impact"].strip(), f["evidence"].strip()]
        )
        if sig:
            root = anchors.setdefault((sig["line"], sig["evidence"]), root)
        # Never fold a higher-severity observation into a lower-severity one.
        if (
            i not in protected
            and root in roots
            and roots[root] not in protected.values()
            and opts["merge_duplicate_findings"]
            and candidates[roots[root]][0]["severity"] <= f["severity"]
        ):
            decisions[key] = "merged:" + roots[root]
            continue
        if root in roots and roots[root] in protected.values():
            challenge[key] = f
        roots.setdefault(root, key)
        match = previous_roots.get(root)
        if not match:
            legacy = previous_roots.get(digest(base))
            prior = previous.get("signatures", {}).get(legacy)
            if prior and sig and prior["evidence"] == sig["evidence"]:
                match = legacy
        if not match:
            match = historical_match(f, sig, previous, old, data["files"])
        manual = previous.get("manual", {}).get(match, {})
        if (manual.get("status") == "false_positive" and manual.get("head") == data.get("head")
                and manual.get("base") == data.get("snapshot", {}).get("base")):
            decisions[key] = "manual_false_positive"
            challenge.pop(key, None)
            roots.pop(root, None)
            continue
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
        candidates[key] = (f, root, sig, match, result)
        prior_text = old.get(match) or previous.get("archive", {}).get(match, {}).get(
            "issue", ""
        )
        if manual.get("status") == "false_positive":
            challenge[key] = dict(f, prior_counterexample=manual["evidence"],
                                  prior_issue_id=match, prior_head=manual["head"])
        elif (
            (
                match in old
                and previous.get("risks", {}).get(match) != adjudication.risk(f)
            )
            or re.search(r"\bP[01]\b", prior_text)
            or f["severity"] in opts["verify_severities"]
            or (opts["independent_verification"] and (f["severity"] == "P2" or f["side"] == "new")
                and "verification_required" in f)
            or f["severity"] in ("P0", "P1")
            or f["design_conflict"]
            or f["complex"]
            or result == "refuted"
            or (result is not None and opts["independent_verification"])
            or f["side"] == "new"
            and not inline.anchor(index, f)
        ):
            challenge[key] = f
    if challenge and (packet.get("module_only") or data.get("_sync") or "contract_evidence" in packet):
        import agent
        usage = agent.usage.get() or {}
        remaining_tokens = opts["token_budget"] - sum(usage.get(k,0) for k in ("input_tokens","output_tokens"))
        if data.get("_document_gaps"):
            remaining_tokens -= min(40000, max(0, remaining_tokens // 3))
        reserved = len(json.dumps([challenge, engine.records], ensure_ascii=False).encode()) + 6500
        packet = verification_packet(data, packet, challenge,
                                     2*min(remaining_tokens,opts["session_input_limit"]) - reserved)
    verdicts = {}
    errors = {}
    failure = (
        "独立复核缺少有效证据" if opts["independent_verification"] else "独立复核未启用"
    )
    if opts["independent_verification"] and challenge:
        import agent

        for _ in range(opts["max_verification_rounds"]):
            remaining = {k: v for k, v in challenge.items() if k not in verdicts}
            if not remaining:
                break
            try:
                verdicts.update(verify(remaining, packet, engine.records, invoke, path))
            except agent.RateLimited:
                raise
            except efficiency.BudgetExceeded:
                reason = (agent.usage.get() or {}).get("budget_reason")
                failure = (
                    "独立复核调用次数已用尽"
                    if reason == "calls"
                    else "独立复核 Token 预算已用尽"
                )
                break
            except (
                ValueError,
                KeyError,
                RuntimeError,
                OSError,
                TimeoutError,
                subprocess.TimeoutExpired,
            ) as exc:
                failure = (
                    "独立复核超时"
                    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
                    else "独立复核执行异常"
                )
                # Preserve the main pass only when the overall task still has time.
                agent.remaining(1)
                break
        if proposals:
            errors.update(sources.repair(verdicts, proposals, packet, invoke, path, agent.usage.get(), opts))
            try:
                retry_document_gaps(data, packet, proposals, verdicts, opts, invoke, path)
                if data.get("_tools") and opts["investigation"]:
                    import investigation
                    investigation.revisit(data,packet,proposals,verdicts,invoke,path,agent.usage.get(),opts)
            except agent.RateLimited:
                raise
            except (efficiency.BudgetExceeded, ValueError, KeyError, RuntimeError,
                    OSError, TimeoutError, subprocess.TimeoutExpired):
                agent.remaining(1)
    for key in old:
        # Fresh has no follow-up inputs. Only a current candidate can reopen a check.
        if data.get("command") == "review fresh":
            continue
        if key in challenge:
            initial = history.get(key)
            c = verdicts.get(key, dict(id=key, status="unknown", evidence=failure))
            if (
                c["status"] == "unknown"
                and initial
                and initial["status"] != "unknown"
                and initial["evidence"].strip()
                and not conflict(initial)
            ):
                c = dict(
                    c,
                    initial=dict(
                        status=initial["status"], evidence=initial["evidence"]
                    ),
                )
            history[key] = reconcile_history(key, c, previous, data, packet)
        c = history.setdefault(
            key, dict(id=key, status="unknown", evidence="缺少复核证据")
        )
        # Only matching a previously fixed archive entry can establish a regression.
        if c["status"] == "regressed":
            c.update(status="unknown", evidence="缺少先前已修复的记录")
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
    display = {}
    signatures = {}
    matched = {}
    reassessed = {}
    aliases = {}
    archived = previous.get("archive", {})
    regressions = {}
    pending = [
        f["path"] + " 高风险意见证据不足"
        for idx, f in enumerate(findings, 1)
        if decisions.get(candidate_id(idx)) in ("insufficient", "unverified_path")
        and f["severity"] in ("P0", "P1")
    ]
    if any(c["status"] == "unknown" and c.get("chain") for c in history.values()):
        pending.append("历史问题证据或归因尚未核实")
    if any(k in challenge and k not in verdicts for k in old):
        pending.append(failure)
    elif any(c.get("initial") for c in history.values()):
        pending.append("历史问题的主检视初判尚未得到独立确认")
    for ident, item in (proposals or {}).items():
        v = verdicts.get(ident)
        if not verified_gap(item, v, packet):
            if v is None:
                code = ("VERIFICATION_BUDGET" if "用尽" in failure else
                        "VERIFICATION_TIMEOUT" if "超时" in failure else "VERIFICATION_ERROR")
                pending.append(failure)
            else:
                code = errors.get(ident) or v.get("citation_error") or sources.outcome(item, v, packet) or "CITATION_LINE_MISMATCH"
                if code == "SOURCE_MISSING" and v.get("status") == "unknown":
                    pending.append(ident + " 独立复核仍缺少必要证据")
                else:
                    pending.append(ident + " " + sources.MESSAGES[code])
            errors[ident] = code
    positions = {}
    accepted_roots = {}
    for key, (f, root, sig, match, local) in candidates.items():
        v = verdicts.get(key)
        if key in challenge and "verification_required" in f and packet.get("head"):
            level = f["severity"]
            if v:
                reason = v.get("citation_error") or next(
                    (r["citation_error"] for r in v.get("citations", []) if r.get("citation_error")), None)
                if reason:
                    errors[key] = reason
            v = challenge_result(f, v, packet)
            if v:
                verdicts[key] = v
            if f["severity"] != level:
                adjustments[key] = "advice:" + level + "->P3"
        # A fact about syntax, a path or one example cannot decide an unrelated claim.
        relation = (v or {}).get("local_relation", "uncertain")
        conflict_local = local in ("confirmed", "refuted") and relation != "unrelated"
        # Legacy responses did not label supplemental checks.
        required = f.get(
            "verification_required",
            f["verification"] != "none" and relation != "unrelated",
        )
        missing = required and (local != "confirmed" or (v and relation != "direct"))
        if missing or (
            key in challenge
            and (
                not v
                or v["status"] != "open"
                or conflict(v)
                or (conflict_local and local == "refuted")
            )
        ):
            decisions[key] = (
                "refuted"
                if v
                and v["status"] == "false_positive"
                and not (conflict_local and local == "confirmed")
                else "unverified"
            )
            if (
                decisions[key] == "unverified"
                and match in old
                and previous.get("risks", {}).get(match) != adjudication.risk(f)
            ):
                history[match] = dict(
                    id=match, status="unknown", evidence="本轮风险等级变化尚未核实"
                )
                pending.append("历史问题风险等级待核实")
            if decisions[key] == "unverified" and missing:
                pending.append(f["path"] + " 缺少必要的本地验证证据")
            elif decisions[key] == "unverified" and f["severity"] == "P2":
                reason = failure if not v else "调用链或反证待核实"
                pending.append(f["path"] + " " + reason)
            elif decisions[key] == "unverified" and f["severity"] in ("P0", "P1"):
                pending.append(f["path"] + " 相关高风险判断缺少一致证据")
            continue
        if opts["independent_verification"] and "verification_required" in f and packet.get("head") and f["side"] != "old":
            before = f["line"]
            role = inline.semantic_anchor(index, f, v or {})
            sig = identity(f, index, hunks)
            positions[key] = dict(original=before, final=f["line"], role=role,
                                  reason=(v or {}).get("anchor_reason", "")[:160])
            if not match:
                match = historical_match(f, sig, previous, old, data["files"])
        if "contract_evidence" in packet and opts["merge_duplicate_findings"]:
            target = next((k for k in accepted_roots.values() if k in refs
                           and same_contract_issue(key, k, verdicts, candidates)), None)
            if target:
                decisions[key] = "merged:" + target
                continue
        if root in accepted_roots and opts["merge_duplicate_findings"]:
            decisions[key] = "merged:" + accepted_roots[root]
            continue
        accepted_roots[root] = key
        if match in old:
            if (
                match in history
                and history[match]["status"] == "unknown"
                and data.get("command") != "review fresh"
            ):
                decisions[key] = "unverified"
                if f["severity"] in ("P0", "P1"):
                    pending.append("高风险候选与历史结论尚未核实")
                continue
            if match in history and history[match]["status"] in CLOSED:
                decisions[key] = "unverified"
                history[match] = dict(
                    id=match, status="unknown", evidence="本轮候选与复核结论冲突"
                )
                pending.append("历史复核与新增问题证据不一致")
                continue
            if data.get("command") == "review fresh":
                history[match] = dict(id=match, status="open", evidence=f["evidence"])
            if sig:
                matched[match] = (
                    sig,
                    [f["path"], sig["line"], f["code"].strip(), f["title"].strip()],
                )
            if match not in reassessed or f["severity"] < reassessed[match]["severity"]:
                reassessed[match] = f
            aliases[root] = match
            decisions[key] = "existing:" + match
            refs[key] = match
            continue
        idx = len(kept) + 1
        if match in archived and archived[match]["status"] == "fixed":
            regressions[str(idx)] = match
        kept.append(f)
        # Grade in the original candidate namespace. Compact IDs are for rendering only.
        refs[key] = key
        display[key] = "N" + str(idx)
        if sig:
            signatures[str(idx)] = sig
        result_roots[str(idx)] = root
        decisions[key] = "publish"
    for key, val in decisions.items():
        if val.startswith("merged:") and val[7:] in refs:
            refs[key] = refs[val[7:]]
    if (
        any(
            c["status"] == "unknown" and re.search(r"\bP[01]\b", old[k])
            for k, c in history.items()
        )
        and data.get("command") != "review fresh"
    ):
        pending.append("部分历史高风险项未能独立核实")
    if findings or old or any("refs" in x for x in answer.get("ratings", [])):
        categories = {k: item[0]["category"] for k, item in candidates.items() if k in refs}
        categories.update({k: f["category"] for k, f in reassessed.items()})
        categories.update({k: v for k, v in previous.get("categories", {}).items()
                           if k in old and k not in categories})
        changes = allocate(answer.get("ratings", []), categories)
        if changes:
            adjustments["allocation"] = changes
        grade(
            answer,
            refs,
            history,
            {
                f["evidence"]
                for j, f in enumerate(findings, 1)
                if candidate_id(j) not in refs
            },
            decisions,
        )
        rated = {
            ref
            for row in answer.get("ratings", [])
            if row.get("value") in ("0", "1", "2")
            for ref in row["refs"]
        }
        for key in sorted(protected.values()):
            v = verdicts.get(key)
            if decisions[key] == "manual_false_positive":
                continue
            if decisions[key] == "refuted" and v and not conflict(v):
                continue
            if not v or v["status"] != "open" or conflict(v) or key not in refs:
                pending.append("跨轮高风险意见尚未核实")
            elif refs[key] not in rated and not (
                (data.get("_sync") or "contract_evidence" in packet) and v.get("chain") == "advice"
                and candidates[key][0]["category"] == "suggestion"
            ):
                pending.append("跨轮高风险意见尚未计入评分")
        for row in answer.get("ratings", []):
            row["refs"] = [display.get(ref, ref) for ref in row["refs"]]
        if (
            not kept
            and not any(c["status"] in ("open", "regressed", "partially_fixed") for c in history.values())
            and answer.get("recommendation") in ("建议暂缓合入", "建议修改后复检")
        ):
            answer["recommendation"] = "需人工确认"
    if pending:
        answer.update(partial=True, gap="；".join(dict.fromkeys(pending))[:220])
    answer.update(
        categories={str(i):f["category"] for i,f in enumerate(kept,1)},
        signatures=signatures,
        matched=matched,
        reassessed=reassessed,
        aliases=aliases,
        findings=kept,
        followup=list(history.values()),
        roots=result_roots,
        regressions=regressions,
    )
    data["_quality"] = dict(
        adjustments=adjustments,
        positions=positions,
        proof_paths={k: sorted({r["path"] for r in proof(v, packet)})
                     for k, v in verdicts.items() if v.get("citations")},
        citation_errors=errors,
        gap_verdicts={k: verdicts.get(k) for k in (proposals or {})},
        decisions=decisions if opts["record_suppressed_findings"] else {},
        counts=dict(Counter(s.split(":")[0] for s in decisions.values())),
        candidates=len(findings),
        independent=sum(v["status"] != "unknown" for v in verdicts.values()),
        screening=[
            dict(
                id=candidate_id(j),
                category=f["category"],
                severity=f["severity"],
                path=f["path"],
                line=f["line"],
                title=f["title"][:140],
                decision=decisions[candidate_id(j)],
            )
            for j, f in enumerate(findings, 1)
        ]
        if opts["record_suppressed_findings"]
        else [],
        reversed=sum(v["status"] == "false_positive" for v in verdicts.values()),
        checks=engine.records,
    )
