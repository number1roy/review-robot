"""Infer static questions from concrete source constructs. Never execute PR code."""

import re
import posixpath
from inline import additions


def requests(files, changes, operators):
    for file in changes:
        path = file["path"]
        text = files.get(path, "")
        added = additions(file["diff"])

        def question(validator, op, **fields):
            return dict(
                path=path,
                validator=validator,
                op=op,
                basis="changed source: " + op,
                **fields,
            )

        if path.endswith(".py"):
            yield question("python", "syntax")
            definitions = set(re.findall(r"(?m)^def (\w+)\(", text))
            for line, code in added.items():
                for name in re.findall(r"(?<![.\w])(\w+)\(", code):
                    if name in definitions and not code.startswith("def "):
                        yield question("python", "arity", symbol=name, line=line)
                for pattern in re.findall(
                    r"""re\.(?:compile|match|search)\(r["']([^"']{1,512})["']""", code
                ):
                    yield question("regex", "compile", pattern=pattern)
        if path.endswith(".pre-commit-config.yaml"):
            for hook in re.findall(r"(?m)^\s*-\s*id:\s*([\w.-]+)\s*$", text)[:4]:
                for target in changes[:3]:
                    yield question(
                        "precommit",
                        "match",
                        hook=hook,
                        input=target["path"],
                        scope="path",
                        expected=True,
                    )
        if path.endswith(".md"):
            for code in added.values():
                for ref in re.findall(r"\]\(([\w./-]+\.[a-z]+)\)", code):
                    source = posixpath.normpath(
                        posixpath.join(posixpath.dirname(path), ref)
                    )
                    yield question(
                        "reference", "link", target=ref, relative=True, source=source
                    )
                for flag in re.findall(r"--[a-z][\w-]+", code):
                    for source in files:
                        if source.endswith(".py") and flag in files[source]:
                            yield question(
                                "documentation", "cli", symbol=flag, source=source
                            )
        if "requirements" in path and path.endswith(".txt"):
            seen = {}
            new_lines = set(added.values())
            for line in text.splitlines():
                m = re.match(r"^([\w.-]+)\s*[<=>]", line)
                if m:
                    seen.setdefault(re.sub("[-_.]+", "-", m[1].lower()), []).append(
                        line.strip()
                    )
            for deps in seen.values():
                if any(d in new_lines for d in deps):
                    yield question("dependency", "bounds", requirements=deps)
        if path in operators:
            for line, code in added.items():
                if line not in operators[path]:
                    continue
                match = re.search(r"\b(\d{1,10})\s*/\s*(\d{1,10})\b", code)
                if match and re.search(r"tile|block", code, re.I):
                    yield question(
                        "operator",
                        "tail",
                        values=list(map(int, match.groups())),
                        line=line,
                    )
                for op, pattern in (
                    ("precision", r"\b(?:float16|bfloat16|half|float32|float)\b"),
                    ("sync", r"\b(?:SyncAll|PipeBarrier|SetFlag|WaitFlag)\b"),
                    ("memory", r"\b(?:DataCopy|memcpy|Malloc|InitBuffer)\b"),
                    ("shape", r"\b(?:GetShape|GetDim|GetShapeSize)\b"),
                ):
                    match = re.search(pattern, code)
                    if match:
                        yield question(
                            "operator", "marker", symbol=match[0], topic=op, line=line
                        )
