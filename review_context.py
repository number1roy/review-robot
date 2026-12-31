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


def sections(path, text, query, limit):
    """Return complete named definitions or Markdown sections with physical offsets."""
    lines = text.splitlines(True)
    tokens = set(re.findall(r"[A-Za-z_]\w{2,}", query))
    spans = []
    if path.endswith(".py"):
        import source_budget
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            return []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in tokens:
                a, b = source_budget._span(node)
                spans.append((a, b, node.name))
    else:
        headers = []
        fence = ""
        for i, line in enumerate(lines, 1):
            marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
            if fence:
                if re.fullmatch(r" {0,3}" + fence + r"[ \t]*", line.rstrip("\r\n")):
                    fence = ""
                continue
            if marker:
                fence = marker[1][0] + "{%d,}" % len(marker[1])
            elif re.match(r"^#{1,6} +", line):
                headers.append((i, line.lstrip("# ").strip()))
        for i, (a, label) in enumerate(headers):
            if label and (label in query or tokens.intersection(re.findall(r"[A-Za-z_]\w{2,}", label))):
                spans.append((a, headers[i+1][0]-1 if i+1 < len(headers) else len(lines), label))
    rows = []
    for a, b, name in sorted(spans, key=lambda s: (s[1]-s[0], s[0])):
        if any(a <= row["start"] <= b for row in rows):
            continue
        part = "".join(lines[a-1:b])
        if len(part) <= limit:
            rows.append(dict(path=path, side="head", start=a, text=part, structured=True,
                             fragment=True, last_complete=True, symbol=name))
            limit -= len(part)
    return rows


def decision_blocks(path, raw, tree, names, limit):
    """For oversized definitions keep contiguous complete decisions with absolute offsets."""
    lines = raw.splitlines(True)
    for fn in tree.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or fn.name not in names:
            continue
        if sum(map(len, lines[fn.lineno-1:fn.end_lineno])) <= 12000:
            continue
        spans = []
        for node in fn.body:
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
                continue
            start, end = node.lineno, node.end_lineno
            if sum(map(len, lines[start-1:end])) > 1500:
                # A long if/elif ladder can contain small independent branches.
                if isinstance(node, ast.If):
                    arm = node
                    while arm is not None:
                        a, b = arm.lineno, arm.body[-1].end_lineno
                        # Include the opening arm when an elif would otherwise
                        # lose its routing condition.
                        if (arm is not node or node.orelse and isinstance(node.orelse[0], ast.If)) and sum(
                                map(len, lines[a-1:b])) <= 4000:
                            spans.append([a,b])
                        branch = arm.orelse[0] if arm.orelse else None
                        arm = (branch if isinstance(branch, ast.If)
                               and lines[branch.lineno-1].lstrip().startswith("elif ") else None)
                continue
            if spans and start <= spans[-1][1]+2:
                spans[-1][1] = end
            else:
                spans.append([start,end])
        for start, end in spans:
            text = "".join(lines[start-1:end])
            if len(text) <= limit:
                yield dict(path=path, side="head", start=start, text=text, structured=True,
                           fragment=True, last_complete=True, symbol=fn.name, scope="statements")
                limit -= len(text)


def api_references(files, gap):
    """Only consult the host's offline catalog. Never follow a URL supplied by a PR."""
    import json
    from pathlib import Path
    catalog = Path(__file__).with_name("api-references.json")
    if not catalog.is_file():
        return {}
    evidence = {}
    for name, item in json.loads(catalog.read_text()).items():
        if not re.search(r"\b" + re.escape(name.split(".")[-1]) + r"\b", gap):
            continue
        call = re.compile(r"(?m)^[+ ][^\n]*?(?<![\w.])" + re.escape(name) + r"\s*\(")
        if any(call.search(f["diff"]) for f in files):
            evidence[name] = item
    return evidence


def registry_entries(tree, names):
    """Locate module dictionaries actually referenced by a requested class."""
    used = {n.id for c in tree.body if isinstance(c, ast.ClassDef) and c.name in names
            for n in ast.walk(c) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Dict):
            continue
        if not any(isinstance(t, ast.Name) and t.id in used for t in node.targets):
            continue
        values = {v.id for v in node.value.values if isinstance(v, ast.Name)}
        if values:
            yield node, values


def mode_sources(rows, docs_text, sources, head, index, load, limit):
    """Follow imported base classes and documented mode literals in reached code."""
    import source_budget
    reached = {r["path"] for r in rows}
    words = set(re.findall(r"[a-zA-Z_][a-zA-Z_0-9]{3,}", docs_text.lower()))
    used = set(re.findall(r'''["']([a-zA-Z_][a-zA-Z_0-9]{3,})["']''', "\n".join(r["text"] for r in rows).lower()))
    candidates = set()
    bases = {}
    for path in sorted(reached):
        raw = sources.get((path, head))
        if not raw:
            continue
        try:
            tree = ast.parse(raw)
        except (ValueError, SyntaxError, RecursionError, OverflowError):
            continue
        symbols = {r.get("symbol") for r in rows if r["path"] == path}
        parents = {b.id for node in tree.body if isinstance(node, ast.ClassDef) and node.name in symbols
                   for b in node.bases if isinstance(b, ast.Name)}
        for module, imp in source_budget._imports(tree, path):
            if index.get(module) not in ("100644", "100755") or module in reached:
                continue
            for alias in imp.names:
                if (alias.asname or alias.name) in parents:
                    bases.setdefault(module, set()).add(alias.name)
            stem = posixpath.basename(module)[:-3]
            if stem in words and stem in used:
                candidates.add(module)
    for module in sorted(bases.keys() - candidates)[:1]:
        if limit <= 0:
            break
        raw = load(module, head)
        if raw:
            for row in sections(module, raw, " ".join(sorted(bases[module])), min(limit, 8000)):
                yield dict(row, ref=head)
                limit -= len(row["text"])
    for module in sorted(candidates)[:2]:
        if limit <= 0:
            break
        raw = load(module, head)
        if raw and len(raw) <= limit:
            yield dict(path=module, ref=head, side="head", start=1, text=raw, structured=True,
                       last_complete=True, symbol=posixpath.basename(module)[:-3])
            limit -= len(raw)


def document_lines(files, gap, head, load, limit):
    """Recover current wording outside the changed hunk for named documents."""
    import source_budget
    def words(text):
        return set(re.findall(r"[a-z_][a-z_0-9]{3,}", text.lower()))
    terms = words(gap)
    keywords = set(re.findall(r"[A-Z][A-Z_0-9]{2,}", gap))
    keywords.update(t.split("_")[0].upper() for t in terms if "_" in t and len(t.split("_")[0]) >= 4)
    paths = [f["path"] for f in files if f["path"].lower().endswith((".md", ".mdx", ".rst"))
             and not f.get("deleted")
             and (posixpath.basename(f["path"]) in gap or
                  posixpath.splitext(posixpath.basename(f["path"]))[0].lower() in terms)]
    terms.update(t.lower() for t in keywords)
    paths.sort(key=lambda p: (p not in gap, posixpath.basename(p) not in gap,
                              "_" not in posixpath.basename(p), posixpath.basename(p)))
    removed={}
    normalized=gap.lower().replace("_","")
    for f in files:
        for line in f.get("diff","").splitlines():
            match=re.match(r"^-\s*\|\s*\x60?(\w{4,})\x60?\s*\|",line)
            if not match:
                continue
            root=match[1].split("_")[0]
            acronym=re.search(r"\b"+re.escape(root.upper())+r"\b",line)
            if match[1].lower().replace("_","") in normalized or acronym:
                stem=match[1].lower().split("_")[0]
                if len(stem)>=4:
                    removed.setdefault(f["path"],set()).add(stem)
                    if not f.get("deleted") and f["path"].lower().endswith((".md",".mdx",".rst")) and f["path"] not in paths:
                        paths.append(f["path"])
    paths.sort(key=lambda p:p not in removed)
    for path in paths[:4]:
        if limit <= 0:
            return
        text = load(path, head)
        if not text:
            continue
        lines = source_budget.physical_lines(text)
        ranked = []
        for n, line in enumerate(lines, 1):
            tokens=words(line)
            hits = terms & tokens
            anchors=removed.get(path,set()) & tokens
            if hits or anchors:
                score=sum(3 if t.upper() in keywords else 1 for t in hits)+6*len(anchors)
                ranked.append((-score,n,line))
        space = min(1600, limit)
        for _, n, line in sorted(ranked)[:3]:
            if len(line) <= space:
                yield dict(path=path, start=n, text=line, ref=head, side="head",
                           fragment=True, last_complete=True, scope="document")
                space -= len(line)
                limit -= len(line)


def implementation(row):
    """Keep both the signature and executable body, with original offsets."""
    import source_budget
    if len(row["text"]) < 3000 or row.get("scope") or not row["path"].endswith(".py"):
        return [row]
    try:
        nodes = ast.parse(row["text"]).body
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return [row]
    if len(nodes) != 1 or not isinstance(nodes[0], (ast.FunctionDef, ast.AsyncFunctionDef)):
        return [row]
    fn = nodes[0]
    if len(fn.body) < 2 or len(ast.get_docstring(fn, clean=False) or "") < 1500:
        return [row]
    doc = fn.body[0]
    lines = source_budget.physical_lines(row["text"])
    if (doc.lineno <= fn.lineno or fn.body[1].lineno <= doc.end_lineno
            or lines[doc.lineno-1][:doc.col_offset].strip()
            or lines[doc.end_lineno-1].encode()[doc.end_col_offset:].strip()):
        return [row]
    return [dict(row, scope="signature", text="".join(lines[:doc.lineno-1])),
            dict(row, scope="implementation", start=row["start"]+doc.end_lineno,
                 text="".join(lines[doc.end_lineno:]))]


def fair_evidence(rows, limit, gap, exclude=()):
    """Select complete candidates across consumers, not in source discovery order."""
    from collections import defaultdict
    labels = {s.lower().replace("-", "_") for s in re.findall(r"[a-zA-Z][a-zA-Z0-9_-]{3,}", gap)}
    groups = defaultdict(list)
    seen = set()
    covered = defaultdict(list)
    for r in exclude:
        if r.get("side") == "head" and r.get("last_complete", True):
            covered[r["path"]].append((r["start"], r["start"] + len(r["text"].splitlines())))
    for row, priority in rows:
        key = row["path"], row["start"], row["text"]
        start = row["start"]
        end = start + len(row["text"].splitlines())
        if key in seen or any(a <= start and end <= b for a,b in covered[row["path"]]):
            continue
        seen.add(key)
        text = row["text"]
        if row.get("scope") == "statements":
            # A lone scalar return or setup assignment cannot prove a branch.
            if not re.search(r"(?m)^\s*(?:if |elif |raise |except |for |while |try:|with |match |return [\w.]+\()", text):
                continue
            matched = any(s in text.lower() for s in labels)
            priority = 0 if matched or "raise " in text else 2
        groups[row["path"]].append((priority, row))

    # One candidate per file per pass within a tier, with tighter budgets
    # still allowing later small definitions to use residual space.
    ordered = []
    crowded = sum(len(r["text"]) for group in groups.values() for p,r in group if p == 0) > limit * 0.85
    for tier in (0, 1, 2):
        queues = [[r for p, r in candidates if p == tier] for candidates in groups.values()]
        for i in range(max(map(len, queues), default=0)):
            for queue in queues:
                if i >= len(queue):
                    continue
                parts = implementation(queue[i]) if crowded else [queue[i]]
                cost = sum(len(r["text"]) for r in parts)
                if cost <= limit:
                    ordered.extend(parts)
                    limit -= cost
    return ordered


def gap_definitions(index, gap, head, load, paths, limit, exclude=(), max_paths=12):
    """Resolve module requests before assembling the final prompt. Names only rank candidates."""
    import source_budget
    words = re.sub(r"[\w./-]+\.py\b", "", gap)
    names = {n for n in re.findall(r"[A-Za-z_][A-Za-z_0-9]{2,}", words) if not n.startswith("__")}
    def tokens(name):
        snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()
        return set(snake.replace("attn", "attention").split("_")) - {"", "get", "set"}
    keys = [tokens(n) for n in sorted(names) if "_" in n or not n.islower()][:64]
    variants = {w for key in keys for w in key if len(w) >= 4 and not w.isalpha()}
    targeted = any(p.endswith(".py") and not p.endswith("__init__.py") for p in paths)
    labels = {t.lower().replace("-", "_") for t in re.findall(r"[A-Za-z]+[-_]?[vV]?\d+", gap)}
    pending = [(p, names, 0) for p in paths if p.endswith(".py")]
    ranked = []
    for p, mode in index.items():
        if not p.endswith(".py") or mode not in ("100644", "100755") or p in paths:
            continue
        if posixpath.basename(p).startswith("test_") and not any(n.startswith("test_") for n in names):
            continue
        stem = tokens(posixpath.basename(p)[:-3])
        score = max((len(k & stem) / len(k | stem) for k in keys if len(k & stem) >= 2), default=0)
        prefix = posixpath.basename(p)[:-3]
        if prefix in names:
            score = 1
        if len(stem) == 1 and len(prefix) >= 3 and any(n.startswith(prefix + "_") for n in names):
            score = max(score, 0.85)
        if score:
            ranked.append((-score, p.count("/_"), p))
    pending.extend((p, names, 0) for _, _, p in sorted(ranked)[:8])
    seen, rows = set(), []
    while pending and len(seen) < max_paths and limit > 0:
        path, wanted, depth = pending.pop(0)
        if path in seen or index.get(path) not in ("100644", "100755"):
            continue
        if not depth and path not in paths:
            found = {r["symbol"] for r, _ in rows}
            stem = tokens(posixpath.basename(path)[:-3])
            if any(tokens(n) <= stem for n in found & names):
                continue
        if depth:
            wanted = wanted.union(*(w for p, w, level in pending if p == path and level))
        raw = load(path, head)
        if not raw:
            continue
        try:
            tree = ast.parse(raw)
        except (ValueError, SyntaxError, RecursionError, OverflowError):
            continue
        if not depth and path in paths:
            # Explicit source paths may identify a class by its module name alone.
            stem = posixpath.basename(path)[:-3].replace("_", "").lower()
            wanted = wanted | {n.name for n in tree.body if isinstance(n, ast.ClassDef)
                               and n.name.lower() == stem}
        if not depth and path not in paths and not any(
                getattr(n, "name", None) in wanted for n in tree.body):
            # A filename match is not a binding. A later explicit import may
            # ask this same file for a different symbol from the cache.
            continue
        seen.add(path)
        if path.endswith("/__init__.py") and depth and not any(
                getattr(n, "name", None) in wanted for n in tree.body):
            for name in sorted(wanted):
                binding = module_binding(raw, name)
                if not binding or not isinstance(binding[0], ast.ImportFrom):
                    continue
                imp, symbol = binding
                for module, node in source_budget._imports(tree, path):
                    if node.lineno == imp.lineno and node.col_offset == imp.col_offset:
                        text = "".join(raw.splitlines(True)[node.lineno-1:node.end_lineno])
                        rows.append((dict(path=path, ref=head, side="head", start=node.lineno,
                                          text=text, structured=True, last_complete=True, symbol=name), 0))
                        pending.insert(0, (module, {symbol}, depth+1))
            continue
        direct = set()
        forwarded = {n.value.func.id for fn in tree.body
                     if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name in wanted
                     for n in fn.body if isinstance(n, ast.Return) and isinstance(n.value, ast.Call)
                     and isinstance(n.value.func, ast.Name)}
        local_imports = {imp for node in tree.body if getattr(node, "name", None) in wanted
                         for imp in ast.walk(node) if isinstance(imp, ast.ImportFrom)}
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name in wanted:
                for fn in node.body:
                    if isinstance(fn, ast.FunctionDef) and fn.name in names:
                        direct.update(filter(None, source_budget._calls(fn)))
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in wanted:
                if not isinstance(node, ast.ClassDef) or not any(
                        isinstance(fn, ast.FunctionDef) and fn.name in names for fn in node.body):
                    direct.update(filter(None, source_budget._calls(node)))
        registered = set()
        if depth == 0:
            for node, values in registry_entries(tree, wanted):
                body = "".join(raw.splitlines(True)[node.lineno-1:node.end_lineno])
                if len(body) <= min(limit, 1200):
                    rows.append((dict(path=path, ref=head, side="head", start=node.lineno, text=body,
                                     fragment=True, structured=True, last_complete=True, symbol="registry"), 0))
                    registered.update(values)
        local = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        # A documented entry may delegate to a sibling before importing its consumer.
        delegates = direct & local if posixpath.basename(path)[:-3] in wanted else set()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in delegates:
                direct.update(filter(None, source_budget._calls(node)))
        # Follow direct imports and, for a named imported class, its helpers.
        if depth == 0 or (depth == 1 and wanted & names):
            children, priority_modules = {}, set()
            owners = {}
            if path in paths:
                for cls in tree.body:
                    if isinstance(cls, ast.ClassDef) and cls.name in wanted:
                        for call in ast.walk(cls):
                            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                                    and isinstance(call.func.value, ast.Name)):
                                owners.setdefault(call.func.value.id, set()).add(call.func.attr)
            for module, imp in source_budget._imports(tree, path):
                for item in imp.names:
                    alias = item.asname or item.name
                    target = module
                    if module not in index and (alias in forwarded or owners and alias in direct):
                        target = module[:-3] + "/__init__.py"
                    if alias in owners and imp in tree.body and alias[:1].isupper():
                        children.setdefault(target, set()).update(owners[alias])
                        priority_modules.add(target)
                    if alias in forwarded or imp in local_imports or (owners and alias in direct and target != module):
                        priority_modules.add(target)
                    if (alias in registered or alias in names or alias in forwarded
                            or alias in direct and (imp in local_imports or alias.islower() and "_" in alias)):
                        children.setdefault(target, set()).add(item.name)
            for module, syms in sorted(children.items(), key=lambda item: bool(item[1] & names)):
                if module not in seen:
                    if (module in priority_modules or syms & (names | registered) or any(s.startswith(("get_", "replace_", "_validate")) for s in syms)
                            or any(tokens(n) <= tokens(s) and len(tokens(n)) >= 2 for s in syms for n in wanted if "_" in n)):
                        # Visit likely entry points before exhausting reads on a
                        # single consumer's dependencies.
                        at = 0
                        if max_paths <= 10 and not syms & (names | registered) and not (
                                owners and (module.endswith("/__init__.py")
                                            or any(s in syms for methods in owners.values() for s in methods))):
                            while at < len(pending) and not pending[at][2]:
                                at += 1
                        pending.insert(at, (module, syms, depth+1))
                    else:
                        pending.append((module, syms, depth+1))
        methods = {n.name for cls in tree.body if isinstance(cls, ast.ClassDef) and cls.name in wanted
                   for n in cls.body if isinstance(n, ast.FunctionDef)}
        helpers = {m for m in direct & methods if m.startswith("_") and not m.startswith("__")}
        helpers.update(name for name in direct & local
                       if name in delegates or path in paths or name.startswith(("_validate", "_resolve")))
        # Directly requested symbols take precedence over local helpers.
        # An explicitly named module and its requested variant need the
        # complete route, including early exits before the selected branch.
        exact = targeted and (path in paths or any(label in path.lower() for label in labels))
        primary = sections(path, raw, " ".join(sorted(wanted)), min(limit, 22000 if exact else 16000))
        selected = {row["symbol"] for row in primary}
        # Include the constructor of a selected method and any directly
        # delegated method on a sibling class, without matching by name alone.
        members = {(c.name, m.name): m for c in tree.body if isinstance(c, ast.ClassDef)
                   for m in c.body if isinstance(m, ast.FunctionDef)}
        related = set()
        for (owner, name), method in members.items():
            if name not in selected or owner in selected:
                continue
            if owner in wanted:
                related.add((owner, "__init__"))
            if depth:
                for call in ast.walk(method):
                    if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                            and isinstance(call.func.value, ast.Name) and call.func.value.id != owner):
                        related.add((call.func.value.id, call.func.attr))
        for key in sorted(related & members.keys()):
            a, b = source_budget._span(members[key])
            body = "".join(raw.splitlines(True)[a-1:b])
            if len(body) <= min(6000, limit):
                rows.append((dict(path=path, ref=head, side="head", start=a, text=body,
                                  structured=True, last_complete=True, symbol=".".join(key)), 0))
        missing = wanted - selected
        for row in decision_blocks(path, raw, tree, missing, 16000):
            rows.append((dict(row, ref=head), 0))
        extra = sections(path, raw, " ".join(sorted(helpers - wanted)), 12000)
        unpacked = {call.value.func.id for fn in tree.body if getattr(fn, "name", None) in wanted
                    for call in ast.walk(fn) if isinstance(call, ast.Assign)
                    and isinstance(call.targets[0], ast.Tuple) and isinstance(call.value, ast.Call)
                    and isinstance(call.value.func, ast.Name)}
        for row in primary + extra:
            if row in extra and any(first["start"] <= row["start"] <
                                    first["start"] + len(first["text"].splitlines()) for first in primary):
                continue
            priority = 0 if exact or row["symbol"] in names or row["symbol"] in registered else 1
            if row in extra:
                priority = 2
            if row["symbol"] in unpacked or (depth and row["symbol"].islower() and row["symbol"] in wanted and len(row["text"]) <= 900):
                priority = 0
            symbol = row["symbol"]
            if symbol.startswith("_resolve") or (depth and tokens(symbol) & variants):
                priority = 0
            if "raise " in row["text"]:
                priority = min(1, priority)
            if depth > 1 and posixpath.basename(path)[:-3] in wanted and (
                    symbol in wanted or "raise " in row["text"]):
                priority = 0
            if targeted and depth and not exact and row["text"].lstrip().startswith("class "):
                priority = max(priority, 1)
            rows.append((dict(row, ref=head), priority))
    return fair_evidence(rows, limit, gap, exclude)


def document_calls(data, index, load, limit):
    # Look up explicitly imported modules even when the import predates the diff.
    calls = {}
    for f in data["files"]:
        added = "\n".join(inline.additions(f["diff"]).values())
        names = set(re.findall(r"\b([A-Za-z_]\w{3,})\s*\(", added))
        if names:
            calls[f["path"]] = names
    seen = set()
    for path in sorted(calls, key=lambda p: -len(calls[p])):
        if limit < 300:
            return
        text = load(path, data["head"]) or ""
        for level, module, symbol, alias in imports(text):
            p = module.replace(".", "/") + ".py"
            if level or index.get(p) not in ("100644", "100755") or alias not in calls[path]:
                continue
            body = load(p, data["head"])
            if not body:
                continue
            query = " ".join(sorted(calls[path] | {symbol}))
            for row in sections(p, body, query, min(6000, limit)):
                key = p, row["start"]
                if key in seen:
                    continue
                seen.add(key)
                anchors = [dict(path=k, symbol=row["symbol"]) for k, names in calls.items()
                           if row["symbol"] in names or alias in names]
                yield dict(row, anchors=anchors, ref=data["head"])
                limit -= len(row["text"])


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
        side = "head" if tip == old or tip == source else "target"
        current = source if side == "head" else tip
        if changed or (docs and RESOURCE.search(current)):
            row = window(path, side, current, RESOURCE, min(remaining, 2600))
            retain(
                dict(
                    row,
                    anchors=anchors,
                    ref=head if side == "head" else target,
                    change=side + "_only" if changed else "identical",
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

    docs = all(f["path"].endswith((".md", ".mdx", ".rst")) for f in data["files"])
    if base and target and (docs or base != target):
        for path, anchors in links(data["files"])[:3]:
            if guide(path, anchors, 0) and not docs:
                break
    if docs and target and meta.get("base_ref") and data.get("repository", "").startswith("gitcode:"):
        # Never fetch a URL from Markdown. Map a same-repo target link to its pinned tree.
        prefix = "https://gitcode.com/" + data["repository"].split(":",1)[1] + "/blob/"
        def local_links(text, ref):
            return re.findall(r"\]\(" + re.escape(prefix + ref + "/") + r"([\w./-]+\.md)\)", text)
        seen = set()
        for f in data["files"]:
            for line, claim in inline.additions(f["diff"]).items():
                if not RESOURCE.search(claim):
                    continue
                for path in local_links(claim, meta["base_ref"]):
                    if path in seen or len(seen) >= 2 or remaining < 300:
                        continue
                    seen.add(path)
                    raw = load(path, target)
                    if not raw:
                        continue
                    anchors = [dict(path=f["path"], line=line, claim=claim[:400])]
                    row = window(path, "target", raw, RESOURCE, min(remaining, 2300))
                    retain(dict(row, anchors=anchors, ref=target, change="target_link"))
                    refs = re.findall(re.escape(prefix) + r"([0-9a-f]{40})/", row["text"])
                    for ref in refs[:1]:
                        if remaining < 300 or path not in local_links(row["text"], ref):
                            continue
                        prior = load(path, ref)
                        if prior:
                            old = window(path, "archive", prior, RESOURCE, min(remaining, 1600))
                            retain(dict(old, anchors=anchors, ref=ref, change="archive_link"))
    if docs and index:
        for row in document_calls(data, index, load, remaining // 2):
            retain(row)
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
