"""Pinned, same-repository evidence. No URL from the PR is fetched directly."""

import base64
import source_budget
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
    if data.get("_sync"):
        audit = dict(status="verified", changed=len(paths))
    else:
        audit = audit_changes(repo, data, opts)
    if audit:
        ctx["tree_audit"] = audit
    history = [
        a[0]
        for k, a in old.get("anchors", {}).items()
        if a and k in old.get("open", {})
    ]
    changes = {f["path"]: f for f in data["files"]}
    choices = list(dict.fromkeys(history + source_budget.rank(data["files"], history)))
    # A complete creation already travels in the diff of a large review.
    if data.get('_sync') or len(choices) > opts["max_context_files"]:
        choices = [p for p in choices if p in history or not (
            changes[p].get("created") and source_budget.creation(changes[p])
            or changes[p].get("deleted") and not source_budget.critical(changes[p]))]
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
    import archive_review
    archive_review.index(index, complete)
    ctx["present"] = []
    count, left, held, remaining = source_budget.limits(data["files"], opts)
    budget = data["_source_budget"] = dict(
        max_reads=count,
        max_chars=left,
        reserved_reads=held,
        reserved_chars=remaining,
        reads=0,
        reused=0,
        recovered_chars=0,
        recovered_reads=0,
    )
    data["_critical"] = [
        p
        for p in choices
        if p in changes and source_budget.critical(changes[p], p in history)
    ]

    base = meta.get("merge_base") or meta.get("base")
    ctx["comparison"] = "merge_base" if meta.get("merge_base") else "target_tip_only"

    def fetch(p, ref, limit):
        if data.get("_pinned_read"):
            import delta
            try:
                return data["_pinned_read"](p, ref, limit)
            except delta.Unavailable:
                pass  # A historical revision can predate the shallow Git cache.
        cache = vars(repo).get("evidence_cache") if opts["cache_context"] else None
        if cache is None:
            return read(repo, p, ref, limit)
        import agent

        return cache.get(
            (repo.key, ref, p, limit),
            lambda: read(repo, p, ref, limit),
            agent.usage.get(),
        )

    import review_context

    docs = bool(paths) and all(p.lower().endswith((".md", ".mdx", ".rst")) for p in paths)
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
            budget["reads"] += 1
            try:
                sources[p, ref] = fetch(p, ref, opts["max_file_size_kb"] * 1024)
            except (OSError, KeyError, ValueError) as exc:
                if getattr(exc, "code", 0) == 429:
                    raise
                sources[p, ref] = None
        else:
            budget["reused"] += 1
        archive_review.source(p, ref, sources[p, ref])
        return sources[p, ref]

    large_docs = (docs and not data["_critical"] and len(paths) > 5
                  and not data.get("focused") and data.get("command") != "incremental")
    doc_reserve = budget["max_chars"] * (65 if len(paths) > 15 else 45) // 100
    if large_docs:
        transfer = max(0, doc_reserve - remaining)
        left -= transfer
        remaining += transfer
        budget["reserved_chars"] += transfer
    # Spend held reads on pinned critical sources before speculative probes.
    moves = sum(bool(f.get("previous_path")) and f["diff"] == "The file is empty"
                for f in changes.values())
    release = min(held, max(0, len(data["_critical"]) + moves - count))
    if len(data["_critical"]) + moves > count + held:
        release = 0
    count += release
    held -= release
    budget["recovered_reads"] = release
    # Only a byte-identical move has no implementation delta. A provider
    # placeholder alone is not sufficient proof.
    for p in list(data["_critical"]):
        f = changes[p]
        prior = f.get("previous_path")
        if (prior and f["diff"] == "The file is empty" and meta.get("merge_base")
                and p not in history and count > len(data["_critical"])):
            current = load(p, data["head"])
            if current and current == load(prior, meta["merge_base"]):
                ctx.setdefault("verified_moves", {})[p] = prior
                data["_critical"].remove(p)
                choices.remove(p)

    if data.get("command") != "incremental" and not data.get("focused") and left >= 300:
        # Keep reads for changed files when resolving external references.
        # The diff already supplies the edited prose. Spend some reads on its sources.
        protected = min(len(changes), count)
        if docs:
            protected = min(count, max(len(history), count // 4))
            if large_docs and not review_context.links(data["files"]):
                protected = min(count, max(protected, count // 2 + int(len(paths) > 15)))
        count -= protected
        rows = review_context.contracts(data, index, load, min(24000 if docs else 12000, left))
        count += protected
        if rows:
            ctx["contracts"] = rows
            left -= sum(len(x.get("text", "")) for x in rows)

    if large_docs:
        # Retain capacity for named gaps rather than a second copy of the docs.
        reserve = count
        count -= reserve
        held += reserve
        budget["reserved_reads"] += reserve

    # Inspect the pinned sizes before choosing representations. Leave the held
    # reads intact and never preempt a higher-priority historical anchor.
    planned = {}
    required_groups = data["_required_groups"] = []
    raw = {}
    if (not data.get("focused") and data.get("command") != "incremental"
            and data["_critical"] and sum((p, data["head"]) not in sources for p in data["_critical"]) <= count):
        raw = {
            p: load(p, data["head"]) for p in data["_critical"]
            if not changes[p].get("deleted") and (not complete or p in index)
        }
        raw = {p: t for p, t in raw.items() if t}
        size = sum(map(len, raw.values()))
        # Leave room for rules, diffs and primary evidence. fit_review enforces
        # the exact serialized limit after routing, including operator rules.
        import agent

        stats = agent.usage.get() or {}
        tokens = min(opts["session_input_limit"], opts["token_budget"]
                     - stats.get("input_tokens", 0) - stats.get("output_tokens", 0))
        # Reserve half the estimated input for non-source content (2 bytes/token).
        room = tokens - sum(len(f["diff"].encode()) for f in data["files"])
        ceiling = min(opts["max_extra_context_chars"], room)
        spent = budget["max_chars"] - remaining - left
        consumers = source_budget.caller_contracts(
            changes, raw, index, load, data["head"], min(32000, max(0, ceiling // 3)),
            required_groups
        ) if count >= len(choices) - len(raw) + 1 and size and ceiling >= 900 else []
        caller_size = sum(len(r["text"]) for r in consumers)
        demand = spent + size + caller_size
        if demand > budget["max_chars"]:
            extra = max(0, min(ceiling, demand + remaining) - budget["max_chars"])
            left += extra
            budget["max_chars"] += extra
            budget["expanded_chars"] = extra
        if demand > budget["max_chars"]:
            planned = source_budget.plan(changes, raw, max(0, left + remaining - caller_size))
        required = sum(sum(len(r["text"]) for r in planned[p]) if p in planned
                       else len(t) for p, t in raw.items())
        if required + caller_size > left + remaining:
            # Never trade critical coverage for a partial external caller.
            consumers = []
            caller_size = 0
            planned = source_budget.plan(changes, raw, left + remaining)
        if consumers:
            ctx.setdefault("contracts", []).extend(consumers)
            left -= caller_size
            budget["caller_chars"] = caller_size
        # Release only the reserve needed for complete structural groups.
        group_chars = sum(len(r["text"]) for group in planned.values() for r in group)
        reclaimed = min(remaining, max(0, group_chars - left))
        remaining -= reclaimed
        left += reclaimed
        budget["recovered_chars"] += reclaimed
        for p, group in planned.items():
            cost = sum(len(r["text"]) for r in group)
            if cost <= left:
                ctx.setdefault("fragments", []).extend(group)
                left -= cost
            else:
                planned[p] = []
        budget["critical_chars"] = size

    supplied_windows = {}

    def supplement(gap):
        nonlocal count, left
        snippets = []
        if not gap:
            return snippets
        # Model usage is known now. Expand only for actual new excerpts.
        hard_room = opts["max_extra_context_chars"] - budget["max_chars"]
        extension = min(hard_room, max(0, data.get("_supplement_room", 0) - left))
        left += extension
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
            if left < 1 or len(snippets) >= 3:
                break
            for side, ref in (
                ("head", data["head"]),
                ("before", meta.get("merge_base")),
            ):
                if (
                    not ref
                    or changes.get(p, {}).get("created" if side == "before" else "deleted")
                    or p in data.get("_sent_context", ctx).get(side, {})
                    or left < 1
                    or len(snippets) >= 3
                ):
                    continue
                raw = load(p, ref)
                if not raw:
                    continue
                if docs and side == "head" and p.endswith((".py", ".md", ".mdx")):
                    sections = review_context.sections(p, raw, gap, min(left, 10000))
                    if sections:
                        for row in sections[:3-len(snippets)]:
                            if row not in data.get('_sent_sections', []):
                                snippets.append(row)
                                left -= len(row["text"])
                                data.setdefault("_sent_sections", []).append(row)
                        break
                if side == "head" and p in changes:
                    parts = source_budget.python_sections(
                        p, raw, changes[p]["diff"], min(left, 6000)
                    )
                    if parts and len(snippets) + len(parts) <= 3:
                        snippets.extend(parts)
                        left -= sum(len(r["text"]) for r in parts)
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
                key = (p, side, start)
                if key in supplied_windows:
                    # A second pass can continue a clipped window, never resend it.
                    start = supplied_windows[key]
                    if start >= len(lines):
                        continue
                    snippet = review_context.excerpt(p, side, lines, start, min(left, 6000))
                if snippet["text"]:
                    supplied_windows[key] = start + len(snippet["text"].splitlines())
                    snippets.append(snippet)
                    left -= len(snippet["text"])
        unused = min(left, extension)
        left -= unused
        growth = extension - unused
        budget["max_chars"] += growth
        budget["expanded_chars"] = budget.get("expanded_chars", 0) + growth
        return snippets

    data["_supplement"] = supplement
    if docs and not data.get("focused") and data.get("command") != "incremental":
        def document_gaps(gap, exclude=None):
            nonlocal left
            paths = gap_paths(index, gap)
            if exclude is not None:
                # The verifier may name a helper without knowing its source path.
                names = set(re.findall(r"[A-Za-z_][A-Za-z_0-9]{2,}", gap))
                for (p, ref), raw in sources.items():
                    if ref == data["head"] and raw and p.endswith(".py") and p not in paths:
                        if names.intersection(re.findall(r"(?m)^\s*(?:async +)?(?:def|class) +(\w+)", raw)):
                            paths.append(p)
            rows = review_context.gap_definitions(
                index, gap, data["head"], load, paths, min(left, max(46000, doc_reserve - 18000)), exclude or (),
                max_paths=min(13, max(10, count - 3)) if large_docs and exclude is None else 12)
            if large_docs and rows and exclude is None:
                # Documented modes can dispatch to a module, not a same-named function.
                docs_text = "\n".join(f["diff"] for f in data["files"])
                linked = list(review_context.mode_sources(
                    rows, docs_text, sources, data["head"], index, load,
                    min(18000, left - sum(len(r["text"]) for r in rows))))
                # A byte-limited main prompt trims from the end. Keep the linked
                # implementations ahead of lower-priority helper definitions.
                rows = linked + rows
                spare = left - sum(len(r["text"]) for r in rows)
                if spare > 0:
                    rows = list(review_context.document_lines(
                        data["files"], gap, data["head"], load, min(4800, spare))) + rows
                data["_doc_evidence"] = rows
            used = sum(len(row["text"]) for row in rows)
            left -= used
            budget["gap_chars"] = budget.get("gap_chars", 0) + used
            return rows
        data["_document_gaps"] = document_gaps

    def original_line(path, ref, code, line):
        # Only compare the host-selected original revision and a current,
        # verified citation. Share the task's existing source read limit.
        prior = load(path, ref)
        if prior is None:
            return None
        current = load(path, data["head"])
        if current is None:
            return None
        return source_budget.compare_citation(path, prior, current, line, code)

    if old.get("open"):
        data["_original_line"] = original_line

    attempted = {('head', p) for p, group in planned.items() if group}
    # Historical anchors and changed hunks supply line numbers even without a symbol name.
    locations = {a[0]: a[1] for a in old.get("anchors", {}).values() if len(a) > 1}
    for f in data["files"]:
        hit = re.search(r"(?m)^@@ -[0-9,]+ \+(\d+)", f["diff"])
        if hit:
            locations.setdefault(f["path"], int(hit[1]))

    def add(p, side, defer=False):
        nonlocal left, remaining
        if not permitted(p) or (side, p) in attempted:
            return
        if side == "head" and index.get(p) in ("120000", "160000", "040000"):
            return
        change = changes.get(p, {})
        if (side == "before" and change.get("created")) or (
            side == "head" and change.get("deleted")
        ):
            attempted.add((side, p))
            return
        if side == "head" and complete and p not in index:
            ctx["missing"].append(p)
            attempted.add((side, p))
            return
        ref = data["head"] if side == "head" else base
        can_finish = (
            not defer and side == "head" and p in data["_critical"] and remaining
        )
        if (left < 1 and not can_finish) or (count < 1 and (p, ref) not in sources):
            if not defer and p in changes:
                ctx["unavailable"].append([side, p, "budget"])
                attempted.add((side, p))
            return
        text = load(p, ref)
        if text is not None and len(text) > left and defer:
            return
        # Do not keep an unused tail if it finishes a known critical file.
        if can_finish and text and left < len(text) <= left + remaining:
            needed = len(text) - left
            left += needed
            remaining -= needed
            budget["recovered_chars"] += needed
        attempted.add((side, p))
        if text is None:
            ctx["unavailable"].append([side, p, "unreadable"])
        elif len(text) <= left:
            ctx[side][p] = text
            left -= len(text)
        else:
            ctx["unavailable"].append([side, p, "budget"])
            if p in locations and side == "head":
                rows = source_budget.fragments(
                    p, text, changes.get(p, {}).get("diff", ""), locations[p], left
                )
                ctx.setdefault("fragments", []).extend(rows)
                left -= sum(len(x["text"]) for x in rows)

    # Delay oversized files until the reserve can cover them. Reuse raw bytes.
    deferred = []
    critical = set(data["_critical"])
    # Do not let optional documents consume the budget of a deferred implementation.
    for p in sorted(choices, key=lambda p: p not in critical and p not in history):
        if deferred and p not in critical and p not in history:
            deferred.append(p)
            continue
        add(p, "head", defer=True)
        if ("head", p) not in attempted:
            deferred.append(p)
    if deferred:
        # Keep a targeted read unless the last slot can close the critical set.
        release = max(0, held - (16 if large_docs else 1))
        pending_reads = [
            p
            for p in deferred
            if p in data["_critical"] and (p, data["head"]) not in sources
        ]
        if held and len(pending_reads) == count + held:
            release = held
        chars = max(0, remaining - min(3000, remaining // 3))
        if large_docs:
            chars = max(0, remaining - doc_reserve)
        count += release
        left += chars
        held -= release
        remaining -= chars
        for p in sorted(deferred, key=lambda p: p not in critical and p not in history):
            add(p, "head")
        budget.update(
            recovered_reads=budget["recovered_reads"] + max(0, release - count),
            recovered_chars=budget["recovered_chars"] + max(0, chars - left),
        )
    for p in history:
        if count > 1 and meta.get("merge_base"):
            add(p, "before")
    for f in data["files"]:
        # Explicit paths in added lines are direct reference candidates.
        for opener, target in re.findall(
            r"(?m)^\+[^\n]*?(\]\(|`)([\w./-]+\.(?:py|md|yaml|json|sh))[`)]", f["diff"]
        ):
            path = posixpath.normpath(
                posixpath.join(posixpath.dirname(f["path"]), target)
            )
            if index.get(path) in ("100644", "100755"):
                ctx["present"].append(path)
            elif opener == "](" or not f["path"].lower().endswith((".md", ".mdx", ".rst")):
                # Code spans often describe a mounted directory or an external repository.
                add(path, "head")
    from planning import dependencies

    if (raw and opts["independent_verification"] and opts["max_model_calls"] >= 4
            and not data.get("_sync") and not data.get("skipped") and count):
        import contract_review
        plan = contract_review.discover(changes, raw, index, load, data["head"],
            min(30000, max(0, opts["max_extra_context_chars"] - budget["max_chars"])))
        if plan:
            data["_contract_plan"] = plan

    # Read the changed side first. Use the remaining allowance for its callers and contracts.
    callers = {row["path"] for row in ctx.get("contracts", []) if row.get("caller")}
    candidates = dependencies(set(paths), index)
    if raw:
        # Probe paired tests before fuzzy matches, even when only the reserve
        # remains. Never spend the last held read on speculative discovery.
        paired = {"test_" + PurePosixPath(p).name for p in raw if p.endswith(".py")}
        def priority(path):
            name = PurePosixPath(path).name
            return 0 if name in paired else 1 if name.startswith("test_") and "contract" in name else 2
        candidates.sort(key=priority)
    for p in candidates:
        if p not in callers:
            if raw and left < 1 and count and priority(p) < 2:
                load(p, data["head"])
            add(p, "head")
    for p in choices:
        if p.endswith(".py"):
            tests = [t for t in index if t.endswith("/test_" + PurePosixPath(p).name)]
            for t in tests[:1]:
                add(t, "head")
    for p in choices:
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
    budget["initial_chars"] = budget["max_chars"] - left
    if raw:
        optional = source_budget.auxiliary_groups(changes, raw, sources, data["head"], required_groups)

        if data.get("_contract_plan"):
            # Reserve complete mandatory groups first, including any discovered
            # while probing adjacent modules. Never spend their budget twice.
            mandatory = sum(len(row["text"]) for group in required_groups for row in group
                            if row not in ctx.get("contracts", ()))
            room = opts["max_extra_context_chars"] - budget["max_chars"] - mandatory
            plan = data["_contract_plan"]
            retained = []
            for row in plan["evidence"]:
                if len(row["text"]) <= room:
                    retained.append(row)
                    room -= len(row["text"])
            plan["evidence"] = retained
            budget["linked_chars"] = sum(len(x["text"]) for x in retained)
            budget["max_chars"] += budget["linked_chars"]

        def refill(sent, fits):
            # No additional reads. Reuse the reserve after routing and module
            # passes, with the final serialized request as the hard boundary.
            nonlocal left
            original = left
            added = 0
            rows = list(sent.get("contracts", []))
            sent["contracts"] = rows
            for i, group in enumerate([*required_groups, *optional]):
                path = group[0]["path"]
                if path in sent.get("head", {}):
                    continue
                pending = [row for row in group if row not in rows]
                cost = sum(len(r["text"]) for r in pending)
                keep = 0 if i < len(required_groups) else min(remaining, 2000)
                if not cost or cost + keep > left + opts["max_extra_context_chars"] - budget["max_chars"]:
                    continue
                rows.extend(pending)
                if not fits():
                    del rows[-len(pending):]
                    continue
                growth = max(0, cost + keep - left)
                budget["max_chars"] += growth
                budget["expanded_chars"] = budget.get("expanded_chars", 0) + growth
                left += growth - cost
                added += cost
            budget["refill_chars"] = added
            # Growth is a separate source of capacity, never count it as reclaimed.
            budget["reserve_used"] = max(0, min(original, remaining) - left)
            if not rows:
                sent.pop("contracts", None)

        if required_groups or optional:
            data["_refill"] = refill
    return ctx
