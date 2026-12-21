import ast
import re
import shlex
from packaging.version import Version
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from verification.evidence import compare, unknown


def declarations(path, text, section):
    # Never combine optional, test, hook and runtime environments.
    if path.endswith("setup.py"):
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call) and ast.unparse(node.func) in ("setup", "setuptools.setup"):
                for kw in node.keywords:
                    if kw.arg == "install_requires":
                        return ast.literal_eval(kw.value)
        return []
    if path.endswith("setup.cfg"):
        import configparser

        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read_string(text)
        return [x.strip() for x in cfg.get("options", "install_requires", fallback="").splitlines()]
    if path.endswith("pyproject.toml"):
        try:
            import tomllib
        except ImportError:
            import tomli as tomllib
        return tomllib.loads(text).get("project", {}).get("dependencies", [])
    if path.endswith(".pre-commit-config.yaml"):
        from .yaml_validator import parse

        return next(
            h.get("additional_dependencies", [])
            for repo in parse(text)["repos"]
            for h in repo["hooks"]
            if h["id"] == section
        )
    if "Dockerfile" in path:
        line = text.splitlines()[int(section) - 1]
        if re.fullmatch(r"RUN (?:python3? -m )?pip3? install [\w.,>=< !-]+", line) and not re.search(
            "[<>]", line
        ):
            return shlex.split(line.partition(" install ")[2])
        return []
    return [x.strip() for x in text.splitlines() if not x.strip().startswith(("#", "-"))]


def validate(r, files):
    deps = r["requirements"]
    declared = declarations(r["path"], files[r["path"]], r.get("section"))
    if not deps or any(not item or item not in declared for item in deps):
        return unknown("unverified declarations")
    parsed = [Requirement(s) for s in deps]
    if len({canonicalize_name(d.name) for d in parsed}) != 1 or any(
        d.url or d.marker or d.extras for d in parsed
    ):
        return unknown("different environments")
    bounds = [s for d in parsed for s in d.specifier]
    if any(s.operator not in ("==", ">=", "<=", ">", "<") or "*" in s.version for s in bounds):
        return unknown("complex constraint")
    low = [(Version(s.version), s.operator == ">") for s in bounds if s.operator in ("==", ">=", ">")]
    high = [(Version(s.version), s.operator != "<") for s in bounds if s.operator in ("==", "<=", "<")]
    if not low or not high:
        return unknown("no opposing bounds")
    lo, strict = max(low)
    hi, inclusive = min(high)
    if lo > hi or (lo == hi and (strict or not inclusive)):
        return compare(False, True)
    if any(all(d.specifier.contains(v) for d in parsed) for v in [lo, hi]):
        return compare(True, True)
    return unknown("no witness")
