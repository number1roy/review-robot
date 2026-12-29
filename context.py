"""Pinned, same-repository evidence. No URL from the PR is fetched directly."""

import base64
import re
from pathlib import PurePosixPath
from urllib.parse import quote
import posixpath
from verification.workspace import safe
from verification.evidence import digest


def references(repo, meta):
    text = meta.get("title", "") + "\n" + meta.get("body", "")
    host = "github.com" if repo.github else "gitcode.com"
    url = (
        r"https://"
        + re.escape(host + "/" + repo.slug)
        + r"/(issues|pull|merge_requests)/(\d{1,10})\b"
    )
    refs = [
        ("issues", int(n))
        for n in re.findall(
            r"(?i)\b(?:fix(?:es|ed)?|clos(?:es|ed)|resolve[sd]?)(?:\s+part\s+of)?\s+#(\d{1,10})\b",
            text,
        )
    ]
    refs.extend(
        ("issues" if t == "issues" else "pulls", int(n))
        for t, n in re.findall(url, text, re.I)
    )
    refs.extend(
        ("issues", int(n))
        for n in re.findall(
            r"(?<![\w/])#(\d{1,10})\b", re.sub(r"https?://\S+", "", text)
        )
    )
    refs.extend(("pulls", int(n)) for n in re.findall(r"(?<!\w)!(\d{1,10})\b", text))
    return list(dict.fromkeys(refs))


DEPENDENCY = re.compile(
    r"(?i)\b(?:fix(?:es|ed)?|clos(?:es|ed)|resolve[sd]?|requires?|depends? on|"
    r"acceptance|criteria|validation|verification|evidence|benchmark|test results?)\b"
    r"|验收|验证|依据|依赖|需求|测试结果|实验数据|证据"
)


def dependencies(repo, meta):
    """Explicit dependencies take precedence over incidental mentions."""
    lines = (meta.get("title", "") + "\n" + meta.get("body", "")).splitlines()
    required = set(
        references(
            repo, {"body": "\n".join(line for line in lines if DEPENDENCY.search(line))}
        )
    )
    return sorted(
        ((kind, n, (kind, n) in required) for kind, n in references(repo, meta)),
        key=lambda x: not x[2],
    )


def lookup(repo, meta, opts):
    refs = []
    if not opts["fetch_related_issues"] or not hasattr(repo, "api"):
        return refs
    for index, (kind, n, required) in enumerate(dependencies(repo, meta)):
        if index >= opts["max_related_issues"]:
            if required:
                refs.append(dict(kind=kind, number=n, required=True, unavailable=True))
            break
        try:
            x = repo.api(f"/{kind}/{n}")
            body = x.get("body") or ""
            refs.append(
                dict(
                    kind="pulls" if x.get("pull_request") else kind,
                    number=n,
                    required=required,
                    state=x.get("state"),
                    title=(x.get("title") or "")[:400],
                    body=body,
                    updated=x.get("updated_at"),
                    digest=digest(body),
                )
            )
        except (ValueError, OSError) as exc:
            if getattr(exc, "code", 0) == 429:
                raise
            refs.append(dict(kind=kind, number=n, required=required, unavailable=True))
    return refs


def permitted(p):
    return safe(p) and not re.search(
        r"(?i)(?:^|/)(?:\.env|id_rsa|credentials|secrets?)|\.(?:pem|key|p12)$", p
    )


def read(repo, path, ref, limit):
    if not permitted(path) or not re.fullmatch("[a-f0-9]{40}", ref or ""):
        raise ValueError("invalid snapshot")
    x = repo.api("/contents/" + quote(path, safe="/"), ref=ref)
    if (
        not isinstance(x, dict)
        or x.get("type") != "file"
        or x.get("path") != path
        or x.get("encoding") != "base64"
    ):
        raise ValueError("unsupported entry")
    if x["size"] > limit or len(x["content"]) > limit * 2 + 100:
        raise ValueError("large source")
    raw = base64.b64decode(x["content"])
    if len(raw) != x["size"] or b"\x00" in raw:
        raise ValueError("incomplete file")
    return raw.decode()


def tree(repo, sha):
    """Return only positively indexed paths; absence requires a complete snapshot."""
    if not re.fullmatch("[a-f0-9]{40}", sha or ""):
        return {}, False
    try:
        obj = repo.api("/git/trees/" + sha, recursive="1", per_page=100)
        entries = {
            row["path"]: row.get("mode") for row in obj["tree"] if safe(row.get("path"))
        }
        return entries, obj.get("truncated") is False and obj.get("sha") == sha
    except (KeyError, TypeError, ValueError, OSError) as e:
        if getattr(e, "code", None) == 429:
            raise
        return {}, False


def common_base(repo, n, meta, head):
    if meta.get("merge_base") or not re.fullmatch("[a-f0-9]{40}", head or ""):
        return
    if not hasattr(repo, "api") or not re.fullmatch(
        "[a-f0-9]{40}", meta.get("base") or ""
    ):
        return
    try:
        if repo.github:
            result = repo.api("/compare/" + meta["base"] + "..." + head, per_page=1)
            base = result["merge_base_commit"]["sha"]
        else:
            # Use GitCode's actual MR diff_refs, never assume a single parent is the merge base.
            page = repo.api("/pulls", state="open", per_page=100)
            entry = next(
                (
                    x
                    for x in page
                    if int(x["number"]) == n
                    and x["head"]["sha"] == head
                    and x["base"]["sha"] == meta["base"]
                ),
                {},
            )
            base = entry.get("diff_refs", {}).get("base_sha")
        if re.fullmatch("[a-f0-9]{40}", base or ""):
            meta["merge_base"] = base
    except (KeyError, TypeError, AttributeError, ValueError, OSError) as e:
        if getattr(e, "code", None) == 429:
            raise


def gap_paths(index, gap):
    """Prefer an explicit path. Never choose among ambiguous suffixes by tree order."""
    paths = {
        p
        for p, mode in index.items()
        if mode in ("100644", "100755")
        and permitted(p)
        and p.endswith((".py", ".cpp", ".cc", ".h", ".hpp", ".yaml", ".json", ".md"))
    }
    ranked = [[], [], []]
    tokens = re.findall(
        r"(?<![A-Za-z0-9_./-])(?:\./)?[A-Za-z0-9_./-]+\.(?:py|cpp|cc|hpp|h|yaml|json|md)(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_])",
        gap,
    )
    for token in dict.fromkeys(tokens):
        name = token.removeprefix("./")
        if "/" in token and name in paths:
            ranked[0].append(name)
            continue
        if token.startswith("./"):
            continue
        matches = [p for p in paths if p == name or p.endswith("/" + name)]
        if len(matches) == 1:
            ranked[1 if "/" in name else 2].append(matches[0])
    return list(dict.fromkeys(p for group in ranked for p in group))


def collect(repo, data, opts, old, related):
    paths = [x["path"] for x in data["files"]]
    meta = data["snapshot"]
    ctx = dict(
        related=related, head={}, before={}, changed=paths, missing=[], unavailable=[]
    )
    if (
        not opts["fetch_full_files"]
        or not hasattr(repo, "api")
        or not re.fullmatch("[a-f0-9]{40}", data["head"])
    ):
        return ctx
    priority = [
        p
        for p in paths
        if re.search(
            r"(?i)(\.ya?ml$|requirements|pyproject|cmakelists|register|setup\.|\.ci/)",
            p,
        )
    ]
    history = [a[0] for a in old.get("anchors", {}).values() if a]
    choices = list(
        dict.fromkeys(priority + history + sorted(paths, key=lambda p: len(p)))
    )
    index, complete = tree(repo, data["head"])
    ctx["present"] = []
    count = opts["max_context_files"]
    left = opts["max_extra_context_chars"]
    base = meta.get("merge_base") or meta.get("base")
    ctx["comparison"] = "merge_base" if meta.get("merge_base") else "target_tip_only"

    def fetch(p, ref, limit):
        cache = vars(repo).get("evidence_cache") if opts["cache_context"] else None
        if cache is None:
            return read(repo, p, ref, limit)
        import agent

        return cache.get(
            (repo.key, ref, p, limit),
            lambda: read(repo, p, ref, limit),
            agent.usage.get(),
        )

    def supplement(gap):
        nonlocal count, left
        snippets = []
        if not gap:
            return snippets
        for p in gap_paths(index, gap):
            if count < 1 or left < 1 or len(snippets) >= 3:
                break
            for side, ref in (
                ("head", data["head"]),
                ("before", meta.get("merge_base")),
            ):
                if (
                    not ref
                    or p in ctx[side]
                    or count < 1
                    or left < 1
                    or len(snippets) >= 3
                ):
                    continue
                count -= 1
                try:
                    raw = fetch(p, ref, opts["max_file_size_kb"] * 1024)
                except (OSError, KeyError, ValueError) as exc:
                    if getattr(exc, "code", 0) == 429:
                        raise
                    continue
                lines = raw.splitlines(keepends=True)
                words = set(re.findall(r"[A-Za-z_]\w{3,}", gap)) - set(
                    re.findall(r"\w+", p)
                )
                hit = next(
                    (
                        i
                        for i, line in enumerate(lines)
                        if words.intersection(re.findall(r"\w+", line))
                    ),
                    0,
                )
                start = max(0, hit - 15) if len(raw) > min(left, 6000) else 0
                text = "".join(lines[start:])[: min(left, 6000)]
                snippets.append(
                    dict(
                        path=p,
                        side=side,
                        start=start + 1,
                        text=text,
                        fragment=text != raw,
                    )
                )
                left -= len(text)
        return snippets

    data["_supplement"] = supplement

    attempted = set()
    # Historical anchors and changed hunks supply line numbers even without a symbol name.
    locations = {a[0]: a[1] for a in old.get("anchors", {}).values() if len(a) > 1}
    for f in data["files"]:
        hit = re.search(r"(?m)^@@ -[0-9,]+ \+(\d+)", f["diff"])
        if hit:
            locations.setdefault(f["path"], int(hit[1]))

    def add(p, side):
        nonlocal left, count
        if not permitted(p) or (side, p) in attempted:
            return
        attempted.add((side, p))
        if count < 1 or left < 1:
            if p in paths and [side, p, "budget"] not in ctx["unavailable"]:
                ctx["unavailable"].append([side, p, "budget"])
            return
        if side == "head" and index.get(p) in ("120000", "160000", "040000"):
            return
        if side == "head" and complete and p not in index:
            ctx["missing"].append(p)
            return
        count -= 1
        try:
            text = fetch(
                p,
                data["head"] if side == "head" else base,
                opts["max_file_size_kb"] * 1024,
            )
            if len(text) > left:
                ctx["unavailable"].append([side, p, "budget"])
                if p in locations and side == "head":
                    start = max(0, locations[p] - 16)
                    window = "".join(text.splitlines(keepends=True)[start:])[
                        : min(left, 6000)
                    ]
                    if window:
                        ctx.setdefault("fragments", []).append(
                            dict(path=p, side=side, start=start + 1, text=window)
                        )
                        left -= len(window)
                return
            ctx[side][p] = text
            left -= len(text)
        except (ValueError, KeyError, OSError) as exc:
            if getattr(exc, "code", 0) == 429:
                raise
            ctx["unavailable"].append([side, p, "unreadable"])

    for p in dict.fromkeys(priority + history):
        add(p, "head")
    for p in dict.fromkeys(priority + history):
        add(p, "before")
    for f in data["files"]:
        # Explicit paths in added lines are direct reference candidates.
        for target in re.findall(
            r"(?m)^\+[^\n]*?(?:\]\(|`)([\w./-]+\.(?:py|md|yaml|json|sh))[`)]", f["diff"]
        ):
            path = posixpath.normpath(
                posixpath.join(posixpath.dirname(f["path"]), target)
            )
            if index.get(path) in ("100644", "100755"):
                ctx["present"].append(path)
            else:
                add(path, "head")
    from planning import dependencies

    # Read the changed side first. Use the remaining allowance for its callers and contracts.
    for p in choices:
        add(p, "head")
    for p in dependencies(set(paths), index):
        add(p, "head")
    for p in choices:
        if p.endswith(".py"):
            tests = [t for t in index if t.endswith("/test_" + PurePosixPath(p).name)]
            for t in tests[:1]:
                add(t, "head")
    for p in choices:
        add(p, "head")
        if p in ctx["head"] and p.endswith(".py"):
            imports = re.findall(
                r"(?m)^(?:from|import) ([a-zA-Z_]\w*(?:\.\w+)*)", ctx["head"][p]
            )
            for name in imports[:8]:
                source = name.replace(".", "/") + ".py"
                if source in index:
                    add(source, "head")
    for p in choices:
        if count > 1 and p in ctx["head"] and meta.get("merge_base"):
            add(p, "before")
    return ctx
