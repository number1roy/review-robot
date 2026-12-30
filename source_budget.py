"""Select bounded source evidence. Never execute code from a reviewed repository."""

import ast
import re
from pathlib import PurePosixPath

import inline
import review_context

CODE = (
    ".py",
    ".pyi",
    ".cpp",
    ".c",
    ".cc",
    ".hpp",
    ".h",
    ".cu",
    ".cuh",
    ".rs",
    ".go",
    ".java",
    ".ts",
    ".js",
    ".sh",
)


def limits(files, opts):
    size = sum(len(f["diff"]) for f in files)
    n = len(files)
    cap = (
        120000 if n > 15 or size > 60000 else 90000 if n > 5 or size > 20000 else 60000
    )
    chars = min(cap, opts["max_extra_context_chars"])
    count = opts["max_context_files"]
    percent = 25 if n > 15 else 20 if n > 5 else 10
    if count < 4 or chars < 12000:
        return count, chars, 0, 0
    return count, chars, max(1, count * percent // 100), chars * percent // 100


def rank(files, history):
    from planning import module

    def key(f):
        path = f["path"]
        kind = module(path)
        if path in history:
            return 0
        if kind == "operator" or (kind == "framework" and path.lower().endswith(CODE)):
            return 1
        if kind in ("tests", "config"):
            return 2
        return 3

    # Interleave directories within each priority, preserving order per directory.
    groups = {}
    for f in files:
        path = f["path"]
        groups.setdefault((key(f), str(PurePosixPath(path).parent)), []).append(path)
    return [
        p
        for _, _, p in sorted(
            (priority, i, p)
            for (priority, _), paths in groups.items()
            for i, p in enumerate(paths)
        )
    ]


def critical(f, historical=False):
    from planning import module

    path = f["path"]
    if (
        not historical
        and module(path)
        not in (
            "operator",
            "config",
            "tests",
        )
        and not path.lower().endswith(CODE)
    ):
        return False
    # Only a complete file creation or deletion can stand on its own.
    lines = f["diff"].splitlines()
    header = inline.HEADER.match(lines[0]) if lines else None
    if not header or f.get("modified"):
        return True
    a, old, b, new = (int(n or 1) for n in header.groups())
    content = [line for line in lines[1:] if not line.startswith("\\ No newline")]
    created = (
        (a, old, b) == (0, 0, 1)
        and new == len(content)
        and all(line.startswith("+") for line in content)
    )
    deleted = (
        (a, b, new) == (1, 0, 0)
        and old == len(content)
        and all(line.startswith("-") for line in content)
    )
    return not ((created and not f.get('deleted')) or (deleted and not f.get('created')))


def _span(node):
    begin = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
    return begin, node.end_lineno


def _calls(node):
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            yield getattr(child.func, "id", getattr(child.func, "attr", None))


def python_sections(path, text, diff, limit):
    """Return a complete group or nothing. Never promote a clipped function."""
    if not path.endswith((".py", ".pyi")):
        return []
    additions = inline.additions(diff)
    if not additions:
        return []
    lines = text.splitlines(True)
    if any(
        i < 1 or i > len(lines) or lines[i - 1].strip() != s
        for i, s in additions.items()
    ):
        return []
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return []
    # Anchor deletion-only edits too. A malformed or partial hunk cannot prove coverage.
    changed = set(additions)
    for hunk in re.split(r"(?m)(?=^@@ )", diff):
        header = inline.HEADER.match(hunk)
        if not header:
            if hunk.startswith("@@ "):
                return []
            continue
        if header[4] == "0":
            # A deleted block has no head-side function to anchor.
            return []
        position = int(header[3])
        old = new = 0
        for line in hunk.split("\n")[1:]:
            old += int(line.startswith(("-", " ")))
            new += int(line.startswith(("+", " ")))
            if line.startswith("-"):
                changed.add(position)
            if line.startswith(("+", " ")):
                if line.startswith("+") and position not in additions:
                    return []
                position += 1
        if (old, new) != (int(header[2] or 1), int(header[4] or 1)):
            return []
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    units = []
    headers = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            methods = [x for x in node.body if isinstance(x, functions)]
            if methods:
                for child in node.body:
                    units.append(child)
                    headers[child] = (_span(node)[0], _span(node.body[0])[0] - 1)
                continue
        units.append(node)
    owners = set()
    for node in units:
        a, b = _span(node)
        if any(i in changed for i in range(a, b + 1)):
            owners.add(node)
            changed.difference_update(range(a, b + 1))
    if changed or not owners:
        return []
    names = {n.name for n in owners if isinstance(n, functions)}
    calls = {name for n in owners for name in _calls(n)}
    selected = owners | {
        n
        for n in units
        if isinstance(n, functions)
        and (n.name in calls or not names.isdisjoint(_calls(n)))
    }
    # Include bindings used by the changed functions and their direct neighbours.
    used = {x.id for n in selected for x in ast.walk(n) if isinstance(x, ast.Name)}
    used.update(
        x.attr for n in selected for x in ast.walk(n) if isinstance(x, ast.Attribute)
    )
    for n in units:
        if isinstance(n, (ast.Import, ast.ImportFrom)) and any(
            (a.asname or a.name.split(".")[0]) in used or a.name == "*" for a in n.names
        ):
            selected.add(n)
        if isinstance(n, (ast.Assign, ast.AnnAssign)) and any(
            isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store) and x.id in used
            for x in ast.walk(n)
        ):
            selected.add(n)
    spans = {_span(n) for n in selected}
    spans.update(headers[n] for n in selected if n in headers)
    rows = []
    for start, end in sorted(spans):
        if end < start:
            continue
        body = "".join(lines[start - 1 : end])
        limit -= len(body)
        if limit < 0 or len(rows) >= 32:
            return []
        rows.append(
            dict(
                path=path,
                side="head",
                start=start,
                text=body,
                fragment=True,
                first_complete=True,
                last_complete=True,
                structured=True,
            )
        )
    for row in rows:
        row["parts"] = len(rows)
    return rows


def fragments(path, text, diff, line, limit):
    rows = python_sections(path, text, diff, limit)
    if rows:
        return rows
    lines = text.splitlines(keepends=True)
    starts = [
        max(0, i - 16)
        for i in dict.fromkeys(
            [line, *map(int, re.findall(r"(?m)^@@ -[0-9,]+ \+(\d+)", diff))]
        )
    ][:4]
    for index, start in enumerate(starts):
        row = review_context.excerpt(
            path, "head", lines, start, min(6000, limit // (len(starts) - index))
        )
        if row["text"]:
            rows.append(row)
            limit -= len(row["text"])
    return rows


def supplied(ctx):
    """Count structured evidence only when every part survived prompt trimming."""
    complete = {p for p, text in ctx.get("head", {}).items() if text.strip()}
    groups = {}
    for row in ctx.get("fragments", []):
        if row.get("side") != "head" or not row.get("text"):
            continue
        if row.get("structured") and row.get("last_complete"):
            groups.setdefault(row["path"], []).append(row)
        elif row.get("fragment") is False:
            complete.add(row["path"])
    for path, rows in groups.items():
        if all(r["parts"] == len(rows) for r in rows):
            complete.add(path)
    return complete


def audit(data, packet, module_paths):
    """Measure what reached the model, not merely what the API returned."""
    budget = data.get("_source_budget")
    if not budget:
        return None
    ctx = packet.get("context", {})
    extra = packet.get("supplement", [])
    full = ctx.get("head", {})
    seen = supplied(ctx) | module_paths | supplied({"fragments": extra})
    required = data["_critical"]
    missing = [p for p in required if p not in seen]
    visible = ctx.get("fragments", [])
    chars = sum(
        len(t) for side in ("head", "before") for t in ctx.get(side, {}).values()
    )
    chars += sum(
        len(r.get("text", "")) for r in [*visible, *ctx.get("contracts", []), *extra]
    )
    return dict(
        **budget,
        diff_read=len(data["files"]) - len(packet.get("unread_files", [])),
        diff_missing=data.get("skipped", 0) + len(packet.get("unread_files", [])),
        critical=len(required),
        covered=len(required) - len(missing),
        missing=missing,
        full_files=len(full),
        fragments=len(visible),
        structured=sum(bool(r.get("structured")) for r in visible),
        module_files=len(module_paths),
        sent_chars=chars,
        caller_sent_chars=sum(len(r["text"]) for r in ctx.get("contracts", []) if r.get("caller")),
        supplemented=int(bool(extra)),
    )


def require_sources(answer, report):
    missing = report["missing"]
    if not missing:
        return
    paths = "、".join(
        "".join(c for c in p if c.isprintable())[:90] for p in missing[:2]
    )
    detail = f"{paths} 等 {len(missing)} 个文件" if len(missing) > 2 else paths
    reason = f"未完整覆盖 {detail} 的变更上下文，无法核实相关行为。"
    answer.update(partial=True, _source_gap=reason)


def _imports(tree, path):
    """Resolve explicit Python imports without importing the target repository."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        root = PurePosixPath()
        if node.level:
            parents = PurePosixPath(path).parents
            if node.level > len(parents):
                continue
            root = parents[node.level - 1]
        module = str(root / (node.module.replace(".", "/") + ".py"))
        yield module, node


def caller_contracts(files, texts, index, load, head, limit):
    """Probe bounded sibling/import candidates, retain only statically linked callers."""
    if limit < 300:
        return []
    symbols = {}
    candidates = set()
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    for p, text in texts.items():
        if not text or not p.endswith(".py"):
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            continue
        lines = inline.additions(files[p]["diff"])
        for node in tree.body:
            if isinstance(node, functions) and any(node.lineno <= i <= node.end_lineno for i in lines):
                symbols.setdefault(p, set()).add(node.name)
        candidates.update(m for m, _ in _imports(tree, p))
    if not symbols:
        return []
    prefixes = {re.sub(r"_v\d+$", "", p[:-3]) for p in symbols}
    siblings = {
        p for p in index if p.endswith(".py")
        and re.sub(r"_v\d+$", "", p[:-3]) in prefixes
    }
    rows = []
    targets = sorted(
        (p for p in (siblings | candidates) - files.keys()
         if index.get(p) in ("100644", "100755")),
        key=lambda p: (p not in siblings, p),
    )
    for p in targets[:4]:
        if limit < 300:
            break
        text = load(p, head)
        if not text or not any(name in text for names in symbols.values() for name in names):
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            continue
        aliases = {}
        for module, imp in _imports(tree, p):
            for item in imp.names:
                if item.name in symbols.get(module, ()):
                    aliases[item.asname or item.name] = (module, item.name, imp)
        if not aliases:
            continue
        lines = text.splitlines(True)
        for fn in tree.body:
            if not isinstance(fn, functions):
                continue
            hit = {call.func.id for call in ast.walk(fn) if isinstance(call, ast.Call)
                   and isinstance(call.func, ast.Name) and call.func.id in aliases}
            if not hit:
                continue
            anchors = [dict(path=aliases[k][0], symbol=aliases[k][1]) for k in sorted(hit)]
            spans = sorted({_span(aliases[k][2]) for k in hit} | {_span(fn)})
            group = [dict(path=p, side="head", ref=head, anchors=anchors, caller=fn.name,
                          start=a, text="".join(lines[a-1:b]), fragment=True,
                          first_complete=True, last_complete=True) for a, b in spans]
            cost = sum(len(r["text"]) for r in group)
            if cost <= limit:
                rows.extend(group)
                limit -= cost
    return rows


def plan(files, texts, available):
    """Keep every critical file represented before spending on full copies."""
    from planning import module

    size = sum(len(t) for t in texts.values() if t)
    if size <= available:
        return {}
    choices = []
    for p, raw in texts.items():
        if raw and p.endswith((".py", ".pyi")):
            parts = python_sections(p, raw, files[p]["diff"], available)
            saved = len(raw) - sum(len(r["text"]) for r in parts)
            if parts and saved > 0:
                choices.append((module(p) != "tests", -saved, p, parts))
    selected = {}
    for _, delta, p, parts in sorted(choices):
        selected[p] = parts
        size += delta
        if size <= available:
            break
    return selected if size <= available else {}
