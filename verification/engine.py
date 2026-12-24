"""Bounded, credential-free subprocess checks, scoped to the current PR snapshot."""

import json
import subprocess
import sys
import time
from functools import lru_cache
from pathlib import Path
from .evidence import digest, unknown
from .workspace import safe

ROOT = Path(__file__).resolve().parent
VERSION = digest([p.read_text() for p in sorted(ROOT.rglob("*.py"))])[:16]
NAMES = (
    "python",
    "precommit",
    "yaml",
    "regex",
    "operator",
    "reference",
    "dependency",
    "documentation",
)


@lru_cache(maxsize=512)
def worker(payload, timeout):
    p = subprocess.run(
        [sys.executable, "-I", str(ROOT / "registry.py")],
        env={},
        input=payload,
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=ROOT,
    )
    if p.returncode:
        raise RuntimeError("verification worker")
    return json.loads(p.stdout)


class Engine:
    def __init__(self, data, opts):
        self.changes = data.get("files", [])
        self.opts = opts
        self.used = 0
        self.records = []
        self.context = data.get("context", {})
        self.files = self.context.get("head", {})
        self.version = {k: data.get(k) for k in ("repository", "head")}
        self.version["base"] = data.get("snapshot", {}).get("base")

    def run(self, ident, request):
        import agent

        r = dict(request)
        name = r.get("validator", "")
        files = {
            k: self.files[k]
            for k in [r.get("path"), r.get("source")]
            if safe(k) and k in self.files
        }
        r["_present"] = self.context.get("present", [])
        r["_missing"] = self.context.get("missing", [])
        payload = json.dumps(
            dict(
                request=r, files=files, version=self.version, validator_version=VERSION
            ),
            sort_keys=True,
        )
        started = time.monotonic()
        opts = self.opts
        remaining = min(
            opts["timeout_per_check"],
            opts["total_timeout"] / (2 if ident in ("auto", "parse", "path") else 1)
            - self.used,
            agent.remaining(5),
        )
        executed = False
        if name not in NAMES or not opts["local_enabled"]:
            result = unknown("unsupported or disabled")
        elif r.get("path") not in files:
            result = unknown("source unavailable")
        elif (
            len(self.records) >= opts["max_verifications_per_review"] or remaining <= 0
        ):
            result = unknown("budget exhausted")
        elif (
            any(
                len(v.encode()) > opts["max_file_size_kb"] * 1024
                for v in files.values()
            )
            or len(json.dumps(r)) > 8192
        ):
            result = unknown("input size limit")
        else:
            try:
                fn = worker if opts["cache_results"] else worker.__wrapped__
                executed = True
                result = fn(payload, remaining)
            except (subprocess.SubprocessError, RuntimeError, ValueError, OSError) as e:
                result = dict(result="error", reason=type(e).__name__)
        elapsed = time.monotonic() - started
        self.used += elapsed
        record = dict(
            self.version,
            executed=executed,
            validator=name,
            scope=dict(path=r.get("path"), operation=r.get("op", name)),
            validator_version=VERSION,
            input_digest=digest(payload),
            finding_id=ident,
            elapsed_ms=round(elapsed * 1000),
            expectation_source=r.get("basis", ""),
            **result,
        )
        self.records.append(record)
        return record

    def capture_symbols(self, anchors, prior):
        symbols = {k: v for k, v in prior.items() if k in anchors}
        for key, anchor in anchors.items():
            path, line, code = anchor[:3]
            if (
                key in symbols
                or path not in self.files
                or not path.endswith(".py")
                or not code.startswith(('"""', "'" * 3))
            ):
                continue
            row = self.run(
                key,
                dict(
                    validator="python",
                    path=path,
                    op="doc_owner",
                    line=line,
                    code=code,
                    basis="current docstring anchor",
                ),
            )
            if row.get("actual"):
                symbols[key] = row["actual"]
        return symbols

    def history_facts(self, previous):
        facts = []
        for key, anchor in previous.get("anchors", {}).items():
            if key not in previous.get("open", {}) or len(anchor) < 3:
                continue
            path, _, code = anchor[:3]
            if path not in self.files or not code:
                continue
            facts.append([key, "original_text_present", code in self.files[path]])
            symbol = previous.get("symbols", {}).get(key)
            if symbol and path.endswith(".py"):
                row = self.run(
                    key,
                    dict(
                        path=path,
                        validator="python",
                        op="docstring",
                        symbol=symbol,
                        expected=False,
                        basis="recorded docstring owner",
                    ),
                )
                facts.append(
                    [key, symbol, "docstring_present", row.get("actual", "unknown")]
                )
        return facts

    def preflight(self, operators=()):
        """Context facts only. Never convert an unmatched sample directly into a defect."""
        facts = []
        limit = self.opts["max_verifications_per_review"] // 2

        def exhausted():
            return (
                len(self.records) >= limit
                or self.used >= self.opts["total_timeout"] / 2
            )

        if exhausted():
            return facts
        for p, s in self.files.items():
            if exhausted():
                break
            if p.endswith((".yaml", ".yml", ".json")) and p in self.context.get(
                "changed", []
            ):
                result = self.run(
                    "parse", dict(validator="yaml", path=p, basis="syntax")
                )
                facts.append([p, "syntax", result.get("actual", "unknown")])
            if p == ".pre-commit-config.yaml" and "collect-profile-selftest" in s:
                for hook in ("check-output-selftest", "collect-profile-selftest"):
                    for stem in (
                        "check_output",
                        "collect_profile",
                        "collect_patch_template",
                    ):
                        path = (
                            ".agents/skills/profiling-collect/scripts/" + stem + ".py"
                        )
                        if exhausted():
                            break
                        row = self.run(
                            "path",
                            dict(
                                validator="precommit",
                                hook=hook,
                                path=p,
                                input=path,
                                scope="path",
                                expected=stem == "check_output"
                                or (
                                    stem == "collect_profile"
                                    and hook == "collect-profile-selftest"
                                ),
                                basis="profiling trigger regression matrix",
                            ),
                        )
                        facts.append([hook, path, row.get("actual", "unknown")])
        from .automatic import requests
        from inline import additions

        selected = {}
        for h in operators:
            selected.setdefault(h["path"], set()).update(additions(h["hunk"]))

        # Reserve half the budget for history and finding-specific questions.
        for request in requests(self.files, self.changes, selected):
            if exhausted():
                break
            row = self.run("auto", request)
            facts.append(
                dict(
                    request=request,
                    result=row["result"],
                    actual=row.get("actual"),
                    expected=row.get("expected"),
                    reason=row.get("reason"),
                )
            )
        return facts
