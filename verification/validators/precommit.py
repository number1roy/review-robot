import re
from identify.identify import tags_from_filename
from verification.evidence import compare, unknown
from .yaml_validator import parse


def match(h, path):
    return bool(
        re.search(h.get("files", ""), path)
        and not re.search(h.get("exclude", "^$"), path)
    )


def validate(r, files):
    obj = parse(files[r["path"]])
    hooks = [
        (source["repo"], h)
        for source in obj["repos"]
        for h in source["hooks"]
        if h.get("alias", h["id"]) == r["hook"]
    ]
    if len(hooks) != 1:
        return unknown("hook missing or ambiguous")
    repo, h = hooks[0]
    if r.get("field") in (
        "language",
        "pass_filenames",
        "additional_dependencies",
        "entry",
        "always_run",
        "files",
        "exclude",
    ):
        return compare(h[r["field"]], r["expected"])
    path = r["input"]
    ok = match(obj, path) and match(h, path)
    if r.get("scope") == "path":
        if type(r.get("expected")) is not bool:
            return dict(
                result="inconclusive",
                actual=ok,
                expected=None,
                reason="path observation only",
            )
        return compare(ok, r["expected"])
    if repo != "local":
        return unknown("remote manifest required")
    stages = h.get("stages") or obj.get("default_stages")
    if stages and r.get("stage", "pre-commit") not in stages:
        return compare(False, r["expected"])
    tags = set(tags_from_filename(path)) | {"file"}
    needed = (
        set(h.get("types", []))
        | set(h.get("types_or", []))
        | set(h.get("exclude_types", []))
    )
    if needed & {"executable", "non-executable", "symlink", "binary", "text"} - tags:
        return unknown("file metadata required")
    ok = ok and set(h.get("types", [])) <= tags
    ok = ok and (not h.get("types_or") or not tags.isdisjoint(h["types_or"]))
    ok = ok and tags.isdisjoint(h.get("exclude_types", []))
    return compare(bool(ok or h.get("always_run")), r["expected"])
