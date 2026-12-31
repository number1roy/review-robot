"""Resolve verbatim quotations against one delivered, revision-pinned packet."""
from collections import defaultdict
import hashlib
import json

import inline
import source_budget


RULE = """
证据定位：引文填 path 和 quote（原文完整一行，不加 diff 前缀，不省略、不改写）。
来自带 evidence_id 的片段时复制其编号，其他情况编号留空。不要计算引用行号。
同一文件重复时用 before/after 给出紧邻原文行，或填 Python symbol 和 callee 消歧。无需限定的字段留空。
只引用当前 head 或新增行。不能用旧版、推断内容、注释中的相似表达式替代原文。
"""


def token(head, row):
    raw = json.dumps([head, row["path"], row.get("start", 1), row["text"],
                      row.get("first_complete", True), row.get("last_complete", True)],
                     ensure_ascii=False).encode()
    return "E" + hashlib.sha256(raw).hexdigest()[:12]


def eligible(head, row, kind):
    return (head and row.get("path") and row.get("text")
            and row.get("side", "head" if kind in ("contracts", "contract_evidence") else "") == "head"
            and row.get("ref", head if kind in ("supplement", "fragments") else None) == head
            and type(row.get("start", 1)) is int and row.get("start", 1) > 0)


def label(packet):
    """Label copies before sizing. The lookup index is built only after trimming."""
    head = packet.get("head")
    if not head:
        return
    if "context" in packet:
        packet["context"] = dict(packet["context"])
    for group, kinds in ((packet, ("supplement", "contract_evidence")),
                         (packet.get("context", {}), ("contracts", "fragments"))):
        for kind in kinds:
            if kind in group:
                group[kind] = [dict(r, evidence_id=token(head, r)) if eligible(head, r, kind)
                               else r for r in group[kind]]


class Index:
    def __init__(self, packet):
        self.head = packet.get("head")
        self.parts = defaultdict(list)
        self.added = {}
        if not self.head:
            return
        ctx = packet.get("context", {})
        for path, text in ctx.get("head", {}).items():
            self.add(path, 1, text, "")
        for f in packet.get("files", []):
            self.added[f["path"]] = inline.additions(f["diff"])
        for group, kinds in ((packet, ("supplement", "contract_evidence")),
                             (ctx, ("contracts", "fragments"))):
            for kind in kinds:
                for row in group.get(kind, []):
                    if not eligible(self.head, row, kind):
                        continue
                    ref = token(self.head, row)
                    if row.get("evidence_id", ref) != ref:
                        continue
                    self.add(row["path"], row.get("start", 1), row["text"], ref, row)

    def add(self, path, start, text, ref, row=None):
        row = row or {}
        lines = source_budget.physical_lines(text)
        complete = row.get("last_complete", not row.get("fragment") or text.endswith("\n"))
        if not complete:
            lines = lines[:-1]
        if not row.get("first_complete", True):
            lines, start = lines[1:], start + 1
        self.parts[path].append((ref, start, lines, row.get("symbol", "")))

    def matches(self, row):
        path, ref = row["path"], row.get("evidence_id", "")
        quote = row.get("quote", row.get("code", "")).strip()
        if not quote or "\n" in quote or "\r" in quote:
            return set()
        hits = set()
        for key, start, lines, symbol in self.parts.get(path, []):
            if ref and key != ref:
                continue
            for i, line in enumerate(lines):
                if line.strip() == quote and compatible(row, lines, i, symbol):
                    hits.add(start + i)
        if not ref:
            added = self.added.get(path, {})
            for n, code in added.items():
                if code == quote and compatible(row, [added.get(n-1, ""), code, added.get(n+1, "")], 1, ""):
                    hits.add(n)
        return hits

    def resolve(self, row):
        if "quote" not in row:
            return row
        hits = self.matches(row)
        out = dict(row, line=0, code=row["quote"].strip())
        if len(hits) == 1:
            out["line"] = hits.pop()
        else:
            out["citation_error"] = "CITATION_AMBIGUOUS" if hits else "CITATION_NOT_FOUND"
        return out


def compatible(row, lines, i, symbol):
    return True


def resolve_main(packet, answer):
    rows = answer.get("gap_checks", [])
    if any("quote" in r for r in rows):
        index = Index(packet)
        answer["gap_checks"] = [index.resolve(r) if r.get("status") == "resolved"
                                else dict(r, line=0, code="") for r in rows]
