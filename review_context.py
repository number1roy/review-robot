"""Collect immutable, line-addressable excerpts for changed docs and examples."""

import ast
import posixpath
import re
import inline

LINK = re.compile(r"\]\((?!/)([\w./-]+\.md)(?:#[^)]*)?\)")
RESOURCE = re.compile(
    r"(?i)\d+\s*(?:卡|张|NPUs?|GPUs?|GB|GiB)|\b(?:Atlas|Ascend)\s*\d+"
)
IMPORT = re.compile(r"(?m)^\s*from\s+[.\w]+\s+import\s+(?:\([^)]*\)|[^\n]+)")


def links(files):
    by_path = {}
    for file in files:
        if not file["path"].lower().endswith((".md", ".mdx")):
            continue
        for n, line in inline.additions(file["diff"]).items():
            if not RESOURCE.search(line):
                continue
            for name in LINK.findall(line):
                p = posixpath.normpath(
                    posixpath.join(posixpath.dirname(file["path"]), name)
                )
                group = by_path.setdefault(p, [])
                group.append(dict(path=file["path"], line=n, claim=line[:400]))
    return sorted(
        by_path.items(),
        key=lambda item: -max(len(RESOURCE.findall(x["claim"])) for x in item[1]),
    )


def imports(text):
    for match in IMPORT.finditer(text):
        try:
            node = ast.parse(match.group().strip()).body[0]
        except (ValueError, SyntaxError, RecursionError):
            continue
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                yield (
                    node.level,
                    node.module or "",
                    alias.name,
                    alias.asname or alias.name,
                )


def complete_lines(text, limit):
    """Keep EOF without a newline, but never turn a prefix into a source line."""
    if len(text) <= limit:
        return text
    end = text.rfind("\n", 0, limit) + 1
    return text[:end]


def excerpt(path, side, lines, start, limit):
    raw = "".join(lines[start:])
    snippet = complete_lines(raw, limit)
    return dict(
        path=path,
        side=side,
        start=start + 1,
        text=snippet,
        fragment=start != 0 or snippet != raw,
        first_complete=True,
        last_complete=True,
    )


def window(path, side, text, anchor, limit):
    lines = text.splitlines(True)
    hit = (
        next((i for i, line in enumerate(lines) if anchor.search(line)), 0)
        if hasattr(anchor, "search")
        else anchor
    )
    row = excerpt(path, side, lines, max(0, hit - 3), limit)
    if row["start"] + len(row["text"].splitlines()) <= hit + 1:
        row = excerpt(path, side, lines, hit, limit)
    return row


def module_binding(text, symbol):
    """Resolve exactly one unconditional module binding without running imports."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return None
    definitions = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    found = []
    pending = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, definitions):
            if node.name == symbol:
                found.append((node, None))
            continue
        if isinstance(node, (ast.ImportFrom, ast.Import)):
            for alias in node.names:
                if alias.name == "*":
                    return None
                if (alias.asname or alias.name.split(".")[0]) == symbol:
                    if isinstance(node, ast.Import):
                        return None
                    found.append((node, alias.name))
            continue
        if (
            isinstance(node, ast.Name)
            and node.id == symbol
            and isinstance(node.ctx, (ast.Store, ast.Del))
        ):
            return None
        if isinstance(node, ast.ExceptHandler) and node.name == symbol:
            return None
        pending.extend(ast.iter_child_nodes(node))
    if len(found) != 1 or found[0][0] not in tree.body:
        return None
    return found[0]


def contracts(data, index, load, remaining):
    # load() debits the shared file allowance, even on failed requests.
    head = data["head"]
    meta = data["snapshot"]
    target, base = meta.get("base"), meta.get("merge_base")
    out = []

    def retain(row):
        nonlocal remaining
        remaining -= len(row.get("text", ""))
        out.append(row)

    def guide(path, anchors, depth):
        if remaining < 300:
            return False
        versions = [load(path, ref) for ref in (base, head, target)]
        old, source, tip = versions
        if None in versions or (source != old and tip != old and source != tip):
            retain(dict(path=path, side="uncertain", anchors=anchors))
            return False
        changed = tip != source
        side = "head" if tip == old else "target"
        current = source if side == "head" else tip
        if changed:
            row = window(path, side, current, RESOURCE, min(remaining, 2600))
            retain(
                dict(
                    row,
                    anchors=anchors,
                    ref=head if side == "head" else target,
                    change=side + "_only",
                )
            )
        if not depth and not RESOURCE.search(current):
            # Follow at most one unambiguous local forwarding link.
            children = set(LINK.findall(current))
            if len(children) == 1:
                child = posixpath.normpath(
                    posixpath.join(posixpath.dirname(path), children.pop())
                )
                if child != path:
                    return guide(child, anchors, 1) or changed
        return changed

    if base and target and target != base:
        # Probe additional candidates when the first link is unchanged.
        for path, anchors in links(data["files"])[:3]:
            if guide(path, anchors, 0):
                break
    # Traverse imports statically. No checkout, import or execution of PR code.

    def resolve(module, symbol, depth, seen):
        if depth > 3 or (module, symbol) in seen:
            return None
        seen.add((module, symbol))
        stem = module.replace(".", "/")
        choices = [
            p
            for p in (stem + ".py", stem + "/__init__.py")
            if index.get(p) in ("100644", "100755")
        ]
        if len(choices) > 1:
            return None
        for p in choices or [stem + "/__init__.py", stem + ".py"]:
            text = load(p, head)
            if not text:
                continue
            binding = module_binding(text, symbol)
            if not binding:
                return None
            node, name = binding
            if name is None:
                row = window(p, "head", text, node.lineno - 1, min(remaining, 2300))
                return row if row["text"] else None
            mod = node.module or ""
            if node.level:
                parts = module.split(".")
                cut = node.level - int(p.endswith("/__init__.py"))
                if cut >= len(parts):
                    return None
                mod = ".".join(parts[: len(parts) - cut] + ([mod] if mod else []))
            return resolve(mod, name, depth + 1, seen)
        return None

    requests = {}
    for f in data["files"]:
        if not f["path"].endswith((".py", ".md", ".mdx")):
            continue
        text = "\n".join(
            l[1:]
            for l in f["diff"].splitlines()
            if l.startswith("+") and not l.startswith("+++")
        )
        for level, module, name, alias in imports(text):
            if level or not module or name == "*":
                continue
            root = module.partition(".")[0]
            if not any(x.startswith(root + "/") or x == root + ".py" for x in index):
                continue
            if not re.search(r"\b" + re.escape(alias) + r"\s*\(", text):
                continue
            requests.setdefault((module, name), []).append(
                dict(path=f["path"], symbol=alias)
            )
    for module, name in sorted(requests, key=lambda k: -len(requests[k])):
        if remaining < 300:
            break
        row = resolve(module, name, 0, set())
        if row:
            retain(dict(row, anchors=requests[module, name], symbol=name, ref=head))
    return out
