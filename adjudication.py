"""Host-side evidence provenance, escalation and final recommendation."""

import re
from verification.evidence import digest
from rules import LOCK, DEST, REVIEW_ID

VERSION = "6.6.3.post6.5.13"
TYPES = ["docs", "feature", "fix", "performance", "numeric", "refactor", "other"]
STATES = ["supported", "bounded", "material", "absent", "contradicted", "unknown"]
RULES = """
只对本次声明评分。文档描述已有行为，可核对源码、接口契约、示例和适用的已有验证；移动限制说明或补充已有路由条件不等于声明新增运行能力，不要求为每个参数新增设备实测。文档构建仅证明构建，不能证明数值行为。新增功能看关键路径和边界，修复看复现和回归，性能看对照、条件和统计，数值看基准、容差和特殊输入，重构看行为等价。相同根因只扣一次。
纯部署指南的声明证据按部署结果判定。材料能对应环境、启动命令或配置路径、实际请求与可核对的产物或结果，且没有矛盾时，部署流程主张评 3。配置预设的参数说明不等于独立实测效果承诺，不因缺少源码提交号、完整配置或逐参数生效日志扣分。旧目录复用等操作错误归正确性。若明确宣称实测优化收益、精度、实际生效率或指定版本兼容，必须核对相应证据，不得以启动成功代替。
"""
INSTRUCTIONS = """
claims 仅列关键可验证主张，每项 claim 写主张，kind 写类型，in_scope 表示属于本次验收，version 区分 current/historical/unknown，method 写验证方式，status 写支持程度，gap 写缺口及其影响。source 用 PR（正文）、issues/编号、pulls/编号或变更文件路径；quote 逐字摘录相应正文或 diff 中能定位的短原文（最多160字符，不能定位则留空）。无主张返回空数组。没有属于本次验收的主张时声明证据必须填 NA。每项声明扣分具体说明已有证据、未支持的主张和影响。P3 的 category 对明确测试缺口用 test_gap，功能缺口用 functional_gap，一般建议用 suggestion。
"""


def inventory(data):
    meta = data.get("snapshot", {})
    sources = {"PR": meta.get("body", "")}
    for row in data.get("context", {}).get("related", []):
        if row.get("required", True):
            sources[f"{row.get('kind')}/{row.get('number')}"] = row.get("body", "")
    for f in data.get("files", []):
        # A changed file named PR or issues/123 must not shadow a document.
        key = f["path"]
        if key in sources:
            sources[key] = None
        else:
            sources[key] = f["diff"]
    return sources


def validate(claims):
    if not isinstance(claims, list):
        raise ValueError("invalid claims")
    for c in claims:
        if (
            not isinstance(c, dict)
            or type(c.get("in_scope")) is not bool
            or c.get("kind") not in TYPES
            or c.get("status") not in STATES
            or c.get("version") not in ("current", "historical", "unknown")
            or not all(
                isinstance(c.get(k), str)
                for k in ("claim", "source", "method", "quote", "gap")
            )
            or not c["claim"].strip()
        ):
            raise ValueError("invalid claim")


def locate(text, quote):
    if not isinstance(quote, str) or not quote.strip() or len(quote) > 160:
        return -1
    if not isinstance(text, str) or not text:
        return -1
    start = text.find(quote)
    return start if text.find(quote, start + 1) < 0 else -1


def unproven(audit):
    return [
        c["id"]
        for c in audit.get("claims", [])
        if c["in_scope"] and (c["offset"] < 0 or c["version"] != "current")
    ]


def proof_anchors(payload, audit, missing_ids):
    """Offer only original, uniquely addressable excerpts to the independent pass."""
    sources = inventory(dict(payload, context=dict(related=payload["related"])))
    anchors = {}
    for c in audit.get("claims", []):
        text = sources.get(c["source"])
        pos = c["offset"]
        if c["id"] in missing_ids and text and pos >= 0:
            quote = text[pos : pos + c["length"]]
            if locate(text, quote) == pos:
                anchors[c["id"]] = dict(
                    source=c["source"], quote=quote, version=c["version"], offset=pos
                )
    body = sources.get("PR") or ""
    number = 0
    for line in body.splitlines():
        if len(line) > 160 or not re.search(
            r"版本|提交|快照|基于|previous|revision|commit|snapshot", line, re.I
        ):
            continue
        if locate(body, line) >= 0:
            number += 1
            anchors[f"V{number}"] = dict(source="PR", quote=line)
            if number >= 12:
                break
    return anchors


def verify_proofs(payload, proofs, missing_ids):
    """Accept only unambiguous anchors within the material actually shown."""
    provided = inventory(dict(payload, context=dict(related=payload["related"])))
    verified = {}
    for item in proofs:
        if not isinstance(item, dict) or item.get("version") not in (
            "current",
            "historical",
        ):
            raise ValueError("invalid proof version")
        key = item["id"]
        source = item["source"]
        quote = item["quote"]
        if not isinstance(quote, str):
            raise ValueError("invalid proof quote")
        anchors = payload.get("proof_anchors", {})
        # Bare C/V numbers are reserved, even if they occur in the PR text.
        if re.fullmatch(r"[CV]\d+", quote.strip(), re.I):
            if quote != key or key not in anchors:
                raise ValueError("invalid proof reference")
            if anchors[key]["source"] != source:
                raise ValueError("wrong proof source")
            quote = anchors[key]["quote"]
        pos = locate(provided.get(source), quote)
        if key in verified or pos < 0:
            raise ValueError("ambiguous proof")
        if item["version"] == "current":
            for anchor in anchors.values():
                if anchor.get("version") != "historical" or anchor["source"] != source:
                    continue
                start = anchor["offset"]
                if pos < start + len(anchor["quote"]) and start < pos + len(quote):
                    raise ValueError("historical evidence needs version relation")
        row = dict(
            source=source,
            offset=pos,
            length=len(quote),
            version=item["version"],
        )
        if item["version"] == "historical":
            relation = item.get("applicability", "")
            if not isinstance(relation, str):
                raise ValueError("invalid version relation")
            if re.fullmatch(r"[CV]\d+", relation.strip(), re.I) and (
                relation not in anchors or not relation.startswith("V")
            ):
                raise ValueError("invalid version reference")
            if relation in anchors and relation.startswith("V"):
                relation = anchors[relation]["quote"]
            offset = locate(provided.get("PR"), relation)
            if offset < 0 or relation == quote or len(relation.strip()) < 8:
                raise ValueError("missing version relation")
            if (
                source == "PR"
                and offset < pos + len(quote)
                and pos < offset + len(relation)
            ):
                raise ValueError("version relation overlaps proof")
            row["applicability"] = dict(
                source="PR", offset=offset, length=len(relation)
            )
        verified[key] = row
    if set(verified) != set(missing_ids):
        raise ValueError("incomplete proof")
    return verified


def inspect(answer, data, packet, prompt, rules, previous, stats):
    validate(answer.get("claims", []))
    sources = inventory(data)
    # Keep document and file identities separate, even for paths such as PR.
    fingerprint = digest(
        [
            inventory(dict(data, files=[])),
            sorted((f["path"], digest(f["diff"])) for f in data.get("files", [])),
        ]
    )
    meta = data.get("snapshot", {})
    stamp = digest([data.get("head"), meta.get("base"), meta.get("title"), fingerprint])
    entries = []
    for i, c in enumerate(answer.get("claims", []), 1):
        name = c["source"]
        text = sources.get(name) or ""
        quote = c["quote"]
        pos = locate(text, quote)
        entries.append(
            dict(
                id=f"C{i}",
                kind=c["kind"],
                version=c["version"],
                in_scope=c["in_scope"],
                status=c["status"],
                source=name if name in sources else None,
                offset=pos,
                length=len(quote),
                claim=digest(c["claim"]),
                method=digest(c["method"]),
                gap=digest(c["gap"]),
            )
        )
    raw = [r["value"] for r in answer.get("ratings", [])]
    if len(raw) != 5:
        raise ValueError("invalid ratings")
    old = previous.get("assessment") or {}
    drift = (
        old.get("snapshot") == stamp
        and old.get("claim") in ("0", "1", "2", "3", "NA")
        and old["claim"] != raw[3]
    )
    audit = dict(
        policy=VERSION,
        snapshot=stamp,
        evidence=fingerprint,
        input=digest(prompt),
        rules=digest(rules),
        review_skill=REVIEW_ID,
        skills=LOCK["commit"] if DEST.is_dir() else "local",
        schema=digest([INSTRUCTIONS, TYPES, STATES]),
        model=(stats or {}).get("model", "codex-default"),
        claims=entries,
        raw=raw,
        proposed=answer.get("recommendation"),
        drift=drift,
        trim=packet.get("context", {}).get("omitted_context", []),
    )

    return audit


def links(audit, rows):
    # Findings are already mapped to the final R/T identifiers by reports.audit.
    for index, row in enumerate(rows, 1):
        if row["value"] not in ("0", "1", "2"):
            continue
        keys = [f"E{index}-{i + 1}" for i in range(len(row["details"]))]
        row["deductions"] = keys
        if index == 4 and not audit.get("review"):
            row["claims"] = [
                c["id"]
                for c in audit["claims"]
                if c["in_scope"] and c["status"] != "supported" and c["offset"] >= 0
            ]
        audit.setdefault("links", []).append(
            dict(deductions=keys, refs=row["refs"], claims=row.get("claims", []))
        )


def dispute(answer, packet, audit):
    value = answer["ratings"][3]["value"]
    if value == "0":
        return "zero"
    if value == "unknown":
        return ""
    if value == "3" and unproven(audit):
        return "invalid_source"
    if answer.get("_shared_claim"):
        return "shared_finding"
    if audit.get("drift"):
        return "changed"
    claims = [c for c in answer.get("claims", []) if c["in_scope"]]
    rows = [c for c in audit.get("claims", []) if c["in_scope"]]
    if value == "1" and (
        sum(len(s) for s in inventory(dict(packet, files=[])).values()) >= 2000
        or any(c["method"] for c in claims)
    ):
        return "material"
    # For pure deployment guides use the same blind adjudicator on both sides
    # of the 2/3 boundary. Never inherit a score from a previous fresh run.
    if (value == "3" and claims and packet.get("file_scope", {}).get("docs_only")
            and re.search(r"部署|\bdeploy(?:ment|ing)?\b", packet.get("snapshot", {}).get("title") or "", re.I)):
        return "documentation"
    if value in ("1", "2") and "claims" in answer:
        files = packet.get("files", [])
        if packet.get("file_scope", {}).get("docs_only") or (
            files
            and all(f["path"].lower().endswith((".md", ".rst", ".mdx")) for f in files)
        ):
            return "documentation"
        if not any(
            c["status"] in ("bounded", "material", "absent", "contradicted")
            and c["gap"].strip()
            and row["offset"] >= 0
            for c, row in zip(claims, rows)
        ):
            return "unlinked"
    if value == "3" and "claims" in answer and not claims:
        return "missing_claims"
    if value in ("3", "NA") and any(
        c["status"] != "supported" or c["gap"].strip() or value == "NA" for c in claims
    ):
        return "conflict"
    return ""


def reasons_for(row):
    return {
        re.sub(r"\s+", " ", s.strip()).rstrip("。.")
        for s in [row["evidence"], *row.get("details", [])]
        if s.strip()
    }


def deduplicate(ratings, audit=None):
    seen = set()
    verified_reasons = set()
    verified_refs = set()
    previous_reasons = set((audit or {}).pop("_claim_reasons", ()))
    order = list(range(len(ratings)))
    # An independently verified claim takes precedence over a matching generic deduction.
    if audit and audit.get("review_result") in (
        "absent",
        "contradicted",
        "material",
        "bounded",
    ):
        order.remove(3)
        order.insert(0, 3)
    for i in order:
        row = ratings[i]
        if row["value"] not in ("0", "1", "2"):
            continue
        reasons = reasons_for(row)
        if i == 3 and order[0] == 3:
            verified_reasons = reasons
            verified_refs = set(row.get("refs", []))
        refs = set(row.get("refs", []))
        shared = refs & verified_refs
        # A sole link follows the matching verified reason. Never infer that
        # different findings are identical merely from matching descriptions.
        transfer = i != 3 and refs and not verified_refs and reasons & verified_reasons
        overlap = (
            (not refs and reasons & seen)
            or (i != 3 and shared and reasons & (verified_reasons | previous_reasons))
            or transfer
        )
        if not overlap:
            seen.update(reasons)
            continue
        if audit is not None:
            audit.setdefault("overlaps", []).append(i + 1)
        covered = reasons <= verified_reasons
        links_covered = not refs or (
            covered and (len(refs) == 1 if transfer else refs <= shared)
        )
        severity_covered = row["value"] == "2" or (
            covered and int(ratings[3]["value"]) <= int(row["value"])
        )
        if i != 3 and reasons <= seen and links_covered and severity_covered:
            if transfer:
                ratings[3]["refs"] = list(row["refs"])
                verified_refs.update(refs)
            row.update(value="3", evidence="", details=[], refs=[])
        else:
            row.update(
                value="unknown",
                evidence="重复与独立扣分依据尚未分离",
                details=[],
                refs=[],
            )


def risk(f):
    gap = f.get("category") in ("test_gap", "functional_gap") or bool(
        re.search(
            r"缺少.{0,20}(?:测试|覆盖)|(?:测试|覆盖).{0,15}(?:缺失|缺口|不足)",
            f["title"],
        )
    )
    return [f["severity"], gap]


def decide(findings, record, previous, partial):
    risks = {}
    unknown = False
    untouched = set(record.get("untouched", ())) if record.get("mode") == "review fresh" else set()
    for key, text in record.get("open", {}).items():
        if key in untouched:
            continue
        check = record.get("checks", {}).get(key, {})
        if check.get("status") == "unknown":
            unknown = True
            continue
        if key in record.get("ids", {}).values():
            continue
        old = record.get("risks", {}).get(key) or previous.get("risks", {}).get(key)
        match = re.match(r"^(?:`.*?` · )?(P[0-3]) · ", text)
        risks[key] = old or [match[1] if match else "unknown", False]
    for i, f in enumerate(findings, 1):
        key = record.get("ids", {}).get(str(i), str(i))
        if isinstance(f, str):
            risks[key] = ["unknown", False]
            continue
        risks[key] = risk(f)
    record["risks"] = {
        **{
            k: v
            for k, v in previous.get("risks", {}).items()
            if k in record.get("open", {})
        },
        **risks,
    }
    levels = {s for s, _ in risks.values()}
    if levels & {"P0", "P1"}:
        return "建议暂缓合入"
    if "P2" in levels:
        return "建议修改后复检"
    if partial or unknown or "unknown" in levels:
        return "需人工确认"
    if any(gap for _, gap in risks.values()):
        return "建议修改后复检"
    return "需人工确认" if risks else "建议合入"
