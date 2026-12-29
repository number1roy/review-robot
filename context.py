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
            r"(?<![\w/])#(\d{1,10})\b", re.sub(r"https?://[^\s，、；。,;]+", " ", text)
        )
    )
    refs.extend(("pulls", int(n)) for n in re.findall(r"(?<!\w)!(\d{1,10})\b", text))
    return list(dict.fromkeys(refs))


DEPENDENCY = re.compile(
    r"(?i)\b(?:fix(?:es|ed)?|clos(?:es|ed)|resolve[sd]?|requires?|depends? on|"
    r"acceptance|criteria|validation|verification|evidence|benchmark|test results?)\b"
    r"|验收|验证|依据|依赖|需求|测试结果|实验数据|证据"
)


DIRECT = re.compile(
    r"(?i)\b(?:fix(?:es|ed)?|clos(?:es|ed)|resolve[sd]?|requires?|depends? on|evidence|acceptance|criteria|test results?)\b|验收|依赖|依据|实验数据|证据"
)
TRIAL = re.compile(
    r"(?i)trial merge|merge (?:test|trial)|\bindependent merge\b|\bmerge(?:d)? independently\b|试合并|独立合入|无冲突"
)


def roles(repo, meta):
    result = {ref: "background" for ref in references(repo, meta)}
    text = meta.get("title", "") + "\n" + meta.get("body", "")
    for sentence in re.split(r"[。；;\r\n]|(?<=[.!?])\s+", text):
        inherited = "background"
        for clause in re.split(
            r"[,，]|\s+and\s+(?=(?:a )?trial merge\b|(?:depends? on|requires?|fixes)\b)",
            sentence,
            flags=re.I,
        ):
            if DIRECT.search(clause):
                inherited = "direct"
            elif DEPENDENCY.search(clause) and not TRIAL.search(clause):
                inherited = "verification"
            elif TRIAL.search(clause):
                inherited = "trial_merge"
            elif re.search(r"背景|仅供参考|\bbackground\b", clause, re.I):
                inherited = "background"
            for ref in references(repo, {"body": clause}):
                if ref not in result or result[ref] == "direct":
                    continue
                if inherited == "direct" or result[ref] in (
                    "background",
                    "trial_merge",
                ):
                    result[ref] = inherited
    return result


def dependencies(repo, meta, reasons=None):
    return sorted(
        (
            (k, n, r in ("direct", "verification"))
            for (k, n), r in (roles(repo, meta) if reasons is None else reasons).items()
        ),
        key=lambda x: not x[2],
    )


def lookup(repo, meta, opts):
    refs = []
    if not opts["fetch_related_issues"] or not hasattr(repo, "api"):
        return refs
    reasons = roles(repo, meta)
    for index, (kind, n, required) in enumerate(dependencies(repo, meta, reasons)):
        role = reasons[kind, n]
        if index >= opts["max_related_issues"]:
            if required:
                refs.append(
                    dict(
                        kind=kind,
                        number=n,
                        role=role,
                        required=True,
                        unavailable=True,
                        failure="reference_limit",
                    )
                )
            continue
        try:
            x = repo.api(f"/{kind}/{n}")
            body = x.get("body") or ""
            refs.append(
                dict(
                    kind="pulls" if x.get("pull_request") else kind,
                    number=n,
                    role=role,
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
            refs.append(
                dict(
                    kind=kind,
                    number=n,
                    role=role,
                    required=required,
                    unavailable=True,
                    failure="unavailable",
                )
            )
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


def tree_ref(repo, commit):
    if not getattr(repo, "github", False):
        return commit
    obj = repo.api("/git/commits/" + commit)
    tree = obj["tree"]["sha"]
    if obj["sha"] != commit or not re.fullmatch("[a-f0-9]{40}", tree):
        raise ValueError("invalid commit or tree")
    return tree


def tree(repo, sha):
    """Return only positively indexed paths; absence requires a complete snapshot."""
    if not re.fullmatch("[a-f0-9]{40}", sha or ""):
        return {}, False
    try:
        sha = tree_ref(repo, sha)
        obj = repo.api("/git/trees/" + sha, recursive="1", per_page=100)
        entries = {
            row["path"]: row.get("mode") for row in obj["tree"] if safe(row.get("path"))
        }
        return entries, obj.get("truncated") is False and obj.get("sha") == sha and (
            getattr(repo, "github", False) or len(obj["tree"]) < 100
        )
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


def pinned_files(repo, ref):
    """Require a complete immutable tree; GitCode paginates recursive listings."""
    if not re.fullmatch("[a-f0-9]{40}", ref or ""):
        raise ValueError("invalid tree ref")
    ref = tree_ref(repo, ref)
    files = {}
    seen = set()
    for page in range(1, 51):
        obj = repo.api("/git/trees/" + ref, recursive="1", per_page=100, page=page)
        if obj["sha"] != ref or obj.get("truncated", False) is not False:
            raise ValueError("tree changed or truncated")
        rows = obj["tree"]
        if not isinstance(rows, list):
            raise ValueError("invalid tree")
        for row in rows:
            name = row["path"]
            if not isinstance(name, str) or not name or name in seen:
                raise ValueError("duplicate tree page or invalid path")
            seen.add(name)
            if row["type"] == "tree":
                continue
            mode = row["mode"]
            if (
                row["type"] not in ("blob", "commit")
                or not re.fullmatch("[0-9a-f]{40}", row["sha"])
                or mode not in ("100644", "100755", "120000", "160000")
            ):
                raise ValueError("invalid file metadata")
            files[name] = (row["sha"], mode)
        if repo.github:
            if obj.get("truncated") is not False:
                raise ValueError("missing tree completeness flag")
            return files
        if len(rows) < 100:
            return files
    raise ValueError("tree pagination limit")


def audit_changes(repo, data, opts):
    """Compare the head with its actual merge base, never the moving target tip."""
    import planning

    meta = data["snapshot"]
    paths = {f["path"] for f in data["files"]}
    declared = planning.declared_count(meta)
    large = sum(len(f["diff"]) for f in data["files"]) > opts["module_chars"]
    if (
        data.get("focused")
        or data.get("command") == "incremental"
        or data.get("skipped")
        or not (
            (declared is not None and declared != len(paths))
            or (large and meta.get("changed_files") is None)
        )
    ):
        return None
    base = meta.get("merge_base")
    if not base:
        return dict(status="unavailable")

    def compare():
        before = pinned_files(repo, base)
        after = pinned_files(repo, data["head"])
        return {
            p for p in before.keys() | after.keys() if before.get(p) != after.get(p)
        }

    try:
        cache = vars(repo).get("evidence_cache") if opts["cache_context"] else None
        changed = (
            cache.get(("tree_diff", base, data["head"]), compare)
            if cache is not None
            else compare()
        )
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
        if getattr(exc, "code", None) == 429:
            raise
        return dict(status="unavailable")
    # A rename accounts for both the removal and addition, but is one PR file.
    old_paths = {
        f["previous_path"] for f in data["files"] if f.get("previous_path")
    } - paths
    missing = changed - paths - old_paths
    extra = (paths | old_paths) - changed
    return dict(
        status="mismatch" if missing or extra else "verified",
        changed=len(changed - old_paths),
        missing=sorted(missing)[:20],
        extra=sorted(extra)[:20],
    )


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
    audit = audit_changes(repo, data, opts)
    if audit:
        ctx["tree_audit"] = audit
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
    if not complete and not getattr(repo, "github", False) and len(index) >= 100:
        try:

            def expand_tree():
                return {
                    p: v[1]
                    for p, v in pinned_files(repo, data["head"]).items()
                    if permitted(p)
                }

            cache = vars(repo).get("evidence_cache") if opts["cache_context"] else None
            index = (
                cache.get(("source_index", repo.key, data["head"]), expand_tree)
                if cache is not None
                else expand_tree()
            )
            complete = True
        except (AttributeError, ValueError, KeyError, TypeError, OSError) as exc:
            if getattr(exc, "code", 0) == 429:
                raise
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

    # Reserve up to three reads for unresolved contracts in large reviews.
    import review_context

    large = len(paths) > 5 and count >= 6 and left >= 12000
    held = min(3, count // 3) if large else 0
    remaining = min(18000, left * 3 // 10) if large else 0
    count -= held
    left -= remaining
    sources = {}

    def load(p, ref):
        nonlocal count
        if not permitted(p) or not re.fullmatch("[a-f0-9]{40}", ref or ""):
            return None
        if ref == data["head"] and index.get(p) in ("120000", "160000", "040000"):
            return None
        if (p, ref) not in sources:
            if count < 1:
                return None
            count -= 1
            try:
                sources[p, ref] = fetch(p, ref, opts["max_file_size_kb"] * 1024)
            except (OSError, KeyError, ValueError) as exc:
                if getattr(exc, "code", 0) == 429:
                    raise
                sources[p, ref] = None
        return sources[p, ref]

    if data.get("command") != "incremental" and not data.get("focused") and left >= 300:
        rows = review_context.contracts(data, index, load, min(12000, left))
        if rows:
            ctx["contracts"] = rows
            left -= sum(len(x.get("text", "")) for x in rows)

    def supplement(gap):
        nonlocal count, left
        snippets = []
        if not gap:
            return snippets
        targets = gap_paths(index, gap)
        if not complete:
            for candidate in re.findall(
                r"(?<![\w./-])[\w.-]+(?:/[\w.-]+)+\.(?:py|cpp|hpp|md|yaml|json)\b", gap
            ):
                if permitted(candidate) and candidate not in targets:
                    targets.append(candidate)
        # Prefer unambiguous module definitions over a guess at a package.
        stems = {}
        for name, mode in index.items():
            if (
                mode in ("100644", "100755")
                and name.endswith(".py")
                and permitted(name)
            ):
                stems.setdefault(PurePosixPath(name).stem, []).append(name)
        for word in re.findall(r"[A-Za-z_]\w{3,}", gap):
            candidates = stems.get(word, [])
            if len(candidates) == 1 and candidates[0] not in targets:
                targets.append(candidates[0])
        for p in targets:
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
                snippet = review_context.excerpt(p, side, lines, start, min(left, 6000))
                if snippet["text"]:
                    snippets.append(snippet)
                    left -= len(snippet["text"])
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
                    snippet = review_context.excerpt(
                        p, side, text.splitlines(keepends=True), start, min(left, 6000)
                    )
                    if snippet["text"]:
                        ctx.setdefault("fragments", []).append(snippet)
                        left -= len(snippet["text"])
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
    count += held
    left += remaining
    return ctx
