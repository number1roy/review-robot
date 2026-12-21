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
NAMES = ("python", "precommit", "yaml", "regex", "operator", "reference", "dependency", "documentation")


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
            k: self.files[k] for k in [r.get("path"), r.get("source")] if safe(k) and k in self.files
        }
        r["_present"] = self.context.get("present", [])
        r["_missing"] = self.context.get("missing", [])
        payload = json.dumps(
            dict(request=r, files=files, version=self.version, validator_version=VERSION),
            sort_keys=True,
        )
        started = time.monotonic()
        opts = self.opts
        remaining = min(
            opts["timeout_per_check"], opts["total_timeout"] - self.used, agent.remaining(5)
        )
        if name not in NAMES or not opts["local_enabled"]:
            result = unknown("unsupported or disabled")
        elif len(self.records) >= opts["max_verifications_per_review"] or remaining <= 0:
            result = unknown("budget exhausted")
        elif (
            any(len(v.encode()) > opts["max_file_size_kb"] * 1024 for v in files.values())
            or len(json.dumps(r)) > 8192
        ):
            result = unknown("input size limit")
        else:
            try:
                fn = worker if opts["cache_results"] else worker.__wrapped__
                result = fn(payload, remaining)
            except (subprocess.SubprocessError, RuntimeError, ValueError, OSError) as e:
                result = dict(result="error", reason=type(e).__name__)
        elapsed = time.monotonic() - started
        self.used += elapsed
        record = dict(
            self.version,
            validator=name,
            validator_version=VERSION,
            input_digest=digest(payload),
            finding_id=ident,
            elapsed_ms=round(elapsed * 1000),
            expectation_source=r.get("basis", ""),
            **result,
        )
        self.records.append(record)
        return record

    def history_facts(self, previous):
        import re

        facts = []
        for key, anchor in previous.get("anchors", {}).items():
            if key not in previous.get("open", {}) or len(anchor) < 3:
                continue
            path, line, code = anchor[:3]
            if path not in self.files or not code:
                continue
            text = self.files[path]
            facts.append([key, "original_text_present", code in text])
            if path.endswith(".py") and code.strip().startswith(('"""', "'''")):
                definitions = re.findall(
                    r"(?m)^\s*(?:async )?def (\w+)\(", "\n".join(text.splitlines()[:line])
                )
                if definitions:
                    row = self.run(
                        key,
                        dict(
                            path=path,
                            validator="python",
                            op="docstring",
                            symbol=definitions[-1],
                            expected=False,
                            basis="previous docstring anchor",
                        ),
                    )
                    facts.append(
                        [key, definitions[-1], "docstring_present", row.get("actual", "unknown")]
                    )
        return facts

    def preflight(self):
        """Context facts only. Never convert an unmatched sample directly into a defect."""
        facts = []
        for p, s in self.files.items():
            if p.endswith((".yaml", ".yml", ".json")) and p in self.context.get("changed", []):
                result = self.run("parse", dict(validator="yaml", path=p, basis="syntax"))
                facts.append([p, "syntax", result.get("actual", "unknown")])
            if p == ".pre-commit-config.yaml" and "collect-profile-selftest" in s:
                for hook in ("check-output-selftest", "collect-profile-selftest"):
                    for stem in ("check_output", "collect_profile", "collect_patch_template"):
                        path = ".agents/skills/profiling-collect/scripts/" + stem + ".py"
                        row = self.run(
                            "path",
                            dict(
                                validator="precommit",
                                hook=hook,
                                path=p,
                                input=path,
                                scope="path",
                                expected=stem == "check_output"
                                or (stem == "collect_profile" and hook == "collect-profile-selftest"),
                                basis="profiling trigger regression matrix",
                            ),
                        )
                        facts.append([hook, path, row.get("actual", "unknown")])
        return facts
