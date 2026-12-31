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


def creation(f):
    lines = f["diff"].split("\n")
    h = inline.HEADER.match(lines[0])
    if not h or not f.get("created") or (h[1], h[2]) != ("0", "0") or h[3] != "1":
        return False
    return len(inline.additions(f["diff"])) == int(h[4] or 1)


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
    lines = physical_lines(text)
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
    # A removed class decorator anchors to the new class header.
    class_spans = set()
    for start, end in headers.values():
        if any(start <= i <= end for i in changed):
            class_spans.add((start, end))
            changed.difference_update(range(start, end + 1))
    owners = set()
    for node in units:
        a, b = _span(node)
        if any(i in changed for i in range(a, b + 1)):
            owners.add(node)
            changed.difference_update(range(a, b + 1))
    # Standalone whitespace outside an AST node has no executable owner.
    changed = {i for i in changed if i not in additions or additions[i]}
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
    spans = {_span(n) for n in selected} | class_spans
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
    lines = physical_lines(text)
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
        if row.get("structured") and row.get("first_complete") and row.get("last_complete"):
            groups.setdefault(row["path"], []).append(row)
        elif row.get("fragment") is False:
            complete.add(row["path"])
    for path, rows in groups.items():
        if len({r["start"] for r in rows}) != len(rows):
            continue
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
    changed = {f["path"] for f in data["files"] if not f.get("deleted")}
    whole = {p for p, text in full.items() if text.strip()}
    whole.update(data.get("_module_full", ()))
    reviewed = {f["path"] for f in packet.get("files", [])} | set(packet.get("module_only", []))
    whole.update(f["path"] for f in data["files"] if f["path"] in reviewed and creation(f) and f["path"] not in packet.get("unread_files", ()))
    whole.update(r["path"] for r in extra if r.get("side") == "head"
                 and r.get("fragment") is False and r.get("text", "").strip())
    expected = data.get("_required_groups", [])
    # Wire identifiers do not change the underlying evidence. All other
    # fields, including revision, side, boundaries and contents, must match.
    contracts = [{k:v for k,v in r.items() if k != "evidence_id"} for r in ctx.get("contracts", [])]
    extra = [{k:v for k,v in r.items() if k != "evidence_id"} for r in extra]
    absent = sorted({group[0]["path"] for group in expected
                     if group[0]["path"] not in whole
                     and not all(r in contracts or r in extra for r in group)})
    linked = {group[0]["path"] for group in expected} - set(required)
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
        missing_evidence=absent,
        evidence_total=len(set(required) | linked),
        evidence_covered=len((set(required) | linked) - set(missing) - set(absent)),
        changed_files=len(changed),
        changed_full=len(whole & changed),
        full_files=len(full),
        fragments=len(visible),
        structured=sum(bool(r.get("structured")) for r in visible),
        module_files=len(module_paths),
        sent_chars=chars,
        caller_sent_chars=sum(len(r["text"]) for r in ctx.get("contracts", []) if r.get("caller")),
        supplemented=int(bool(extra)),
    )


def require_sources(answer, report):
    missing = list(dict.fromkeys(report["missing"] + report.get("missing_evidence", [])))
    if not missing:
        return
    paths = "、".join(
        "".join(c for c in p if c.isprintable())[:90] for p in missing[:2]
    )
    detail = f"{paths} 等 {len(missing)} 个文件" if len(missing) > 2 else paths
    reason = f"未完整覆盖 {detail} 的变更上下文，无法核实相关行为。"
    if report.get("missing_evidence"):
        reason = f"未完整覆盖 {detail} 的关键实现、调用或测试证据。"
    answer.update(partial=True, _source_gap=reason)


def physical_lines(text):
    # Python treats FF and Unicode separators inside comments as ordinary bytes.
    return re.findall(r"[^\r\n]*(?:\r\n?|\n)|[^\r\n]+$", text)


def bound_calls(tree):
    """Map simple calls to unique lexical from-imports. Ambiguity is not proof."""
    scope = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef,
             ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
    bindings, calls, parent = {}, [], {}
    stack = [(tree, tree)]
    while stack:
        node, owner = stack.pop()
        names = bindings.setdefault(owner, {})
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for item in node.names:
                names.setdefault(item.asname or item.name.split('.')[0], []).append((node, item))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            calls.append((owner, node))
        elif isinstance(node, ast.arg):
            names[node.arg] = [None]
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            names[node.id] = [None]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler)):
            names[node.name] = [None]
        if isinstance(node, scope):
            parent[node] = owner
            owner = node
        stack.extend((child, owner) for child in ast.iter_child_nodes(node))
    result = {}
    for owner, call in calls:
        while owner:
            hits = bindings[owner].get(call.func.id)
            if hits:
                if len(hits) == 1 and hits[0] and hits[0][0].lineno < call.lineno:
                    result[call] = hits[0]
                break
            owner = parent.get(owner)
    return result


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


def caller_contracts(files, texts, index, load, head, limit, required=None):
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
        modules = dict((imp, module) for module, imp in _imports(tree, p))
        links = bound_calls(tree)
        lines = physical_lines(text)
        for fn in tree.body:
            if not isinstance(fn, functions):
                continue
            hit = [(modules[imp], item.name, imp) for call in ast.walk(fn) if call in links
                   for imp, item in [links[call]] if item.name in symbols.get(modules.get(imp), ())]
            if not hit:
                continue
            anchors = [dict(path=m, symbol=name) for m, name in sorted({x[:2] for x in hit})]
            spans = sorted({_span(imp) for _, _, imp in hit if imp not in list(ast.walk(fn))} | {_span(fn)})
            group = [dict(path=p, side="head", ref=head, anchors=anchors, caller=fn.name,
                          start=a, text="".join(lines[a-1:b]), fragment=True,
                          first_complete=True, last_complete=True) for a, b in spans]
            cost = sum(len(r["text"]) for r in group)
            if required is not None:
                required.append(group)
            if cost <= limit:
                rows.extend(group)
                limit -= cost
    return rows


def schema_sections(path, text, diff):
    """Only exact, complete multiline Torch m.def registrations qualify."""
    if not path.endswith((".cpp", ".cc")):
        return []
    edits = inline.additions(diff)
    if not edits or len(re.findall(r"(?m)^@@ ", diff)) != 1:
        return []
    lines = physical_lines(text)
    if any(n < 1 or n > len(lines) or lines[n-1].strip() != v for n,v in edits.items()):
        return []
    start, end = min(edits)-1, max(edits)-1
    while start and lines[start-1].rstrip().endswith("\\"):
        start -= 1
    while end+1 < len(lines) and lines[end].rstrip().endswith("\\"):
        end += 1
    body = "".join(lines[start:end+1])
    if not re.fullmatch(r'\s*\w+\.def\("[^"]+"\);\s*', body):
        return []
    return [dict(path=path, side="head", start=start+1, text=body, structured=True,
                 fragment=True, parts=1, first_complete=True, last_complete=True)]


def plan(files, texts, available):
    """Keep every critical file represented before spending on full copies."""
    from planning import module

    size = sum(len(t) for t in texts.values() if t)
    if size <= available:
        return {}
    choices = []
    for p, raw in texts.items():
        if raw:
            parts = python_sections(p, raw, files[p]["diff"], available) or schema_sections(
                p, raw, files[p]["diff"])
            saved = len(raw) - sum(len(r["text"]) for r in parts)
            if parts and saved > 0:
                choices.append((module(p) != "tests", -saved, p, parts))
    selected = {}
    for _, delta, p, parts in sorted(choices):
        selected[p] = parts
        size += delta
        if size <= available:
            break
    return selected


def auxiliary_groups(files, raw, cached, head, required):
    """Bind directly imported symbols to whole definitions and relevant test methods."""
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    changed, imports = {}, {}
    for p, text in raw.items():
        if not p.endswith(".py"):
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            continue
        edits = inline.additions(files[p]["diff"])
        for node in tree.body:
            if isinstance(node, functions) and any(node.lineno <= i <= node.end_lineno for i in edits):
                changed.setdefault(p, set()).add(node.name)
        calls = {link for call, link in bound_calls(tree).items()
                 if any(call.lineno <= line <= call.end_lineno for line in edits)}
        for module, imp in _imports(tree, p):
            for item in imp.names:
                imports.setdefault(module, []).append((p, item.name, (imp, item) in calls))

    optional = []
    for (p, ref), text in cached.items():
        if ref != head or not text or not p.endswith(".py") or p in files:
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            continue
        lines = physical_lines(text)

        def retain(nodes, anchors, role, necessary):
            rows = []
            for a, b in sorted({_span(n) for n in nodes}):
                rows.append(dict(path=p, ref=head, side="head", anchors=anchors,
                                 role=role, start=a, text="".join(lines[a-1:b]),
                                 first_complete=True, last_complete=True, fragment=True))
            (required if necessary else optional).append(rows)

        for node in tree.body:
            if isinstance(node, functions):
                links = [x for x in imports.get(p, ()) if x[1] == node.name]
                if links:
                    retain([node], [dict(path=f, symbol=s) for f, s, _ in links],
                           "definition", any(x[2] for x in links))

        # A name match alone cannot establish relevance. Check the imported
        # module and the actual call, including test-local aliases.
        bindings = {imp: module for module, imp in _imports(tree, p) if module in files}
        calls = bound_calls(tree)
        for node in ast.walk(tree):
            if not isinstance(node, functions) or not node.name.startswith("test_"):
                continue
            hits = [(bindings[imp], imp, item.name) for call in ast.walk(node) if call in calls
                    for imp, item in [calls[call]] if imp in bindings]
            if hits:
                retain([node] + [imp for _, imp, _ in hits if imp in tree.body],
                       [dict(path=m, symbol=s) for m, _, s in hits], "test",
                       any(s in changed.get(m, ()) for m, _, s in hits))
    return sorted(optional, key=lambda g: g[0]["role"] != "test")[:32]


def _citation_scope(text, lines, code):
    """Resolve matching physical lines to qualified Python owners and branches."""
    tree = ast.parse(text)
    definitions = (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    owners = {()}
    repeated = set()
    hits = {}
    stack = [(tree, (), ())]
    while stack:
        node, owner, branch = stack.pop()
        if isinstance(node, definitions):
            owner += ((type(node).__name__, node.name),)
            if owner in owners:
                repeated.add(owner)
            owners.add(owner)
        if isinstance(node, ast.stmt) and lines[node.lineno - 1] == code:
            hits[node.lineno] = (owner, branch)
        for field, value in ast.iter_fields(node):
            children = value if isinstance(value, list) else (value,)
            nested = branch
            if isinstance(node, (ast.If, ast.While, ast.For, ast.AsyncFor, ast.Try,
                                 ast.With, ast.AsyncWith, ast.ExceptHandler)):
                predicate = getattr(node, "test", None) or getattr(node, "iter", None)
                nested += ((type(node).__name__, field, ast.dump(predicate) if predicate else None),)
            for child in children:
                if isinstance(child, ast.AST):
                    stack.append((child, owner, nested))
    return owners, repeated, hits


def compare_citation(path, prior, current, number, code):
    """True for pre-existing evidence, False for new evidence, None if ambiguous."""
    before, after = ([line.strip() for line in physical_lines(text)] for text in (prior, current))
    if not code or not 1 <= number <= len(after) or after[number - 1] != code:
        return None
    if not path.endswith((".py", ".pyi")):
        # Multiple examples may use the same new command. Absence from the
        # complete old file proves novelty even when the new line repeats.
        if code not in before and path.lower().endswith((".md", ".mdx", ".rst")):
            return False
        if after.count(code) != 1:
            return None
        if code not in before:
            return False
        # No reliable parser here. A moved line alone cannot prove provenance.
        if before.count(code) == 1 and before[:number] == after[:number]:
            return True
        return None
    try:
        _, duplicates, hits = _citation_scope(current, after, code)
        old_owners, old_duplicates, old_hits = _citation_scope(prior, before, code)
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return None
    if number not in hits:
        return None
    owner, branch = hits[number]
    if any(owner[:i] in duplicates | old_duplicates for i in range(1, len(owner)+1)):
        return None
    if sum(scope == owner for scope, _ in hits.values()) != 1:
        return None
    matches = [context for scope, context in old_hits.values() if scope == owner]
    if not matches:
        return False if owner in old_owners or code not in before else None
    return True if matches == [branch] else None
