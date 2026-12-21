import posixpath
from verification.workspace import safe
from verification.evidence import compare, unknown


def validate(r, files):
    target = r["target"]
    if target not in files[r["path"]]:
        return unknown("reference not in source")
    if r.get("relative"):
        target = posixpath.normpath(posixpath.join(posixpath.dirname(r["path"]), target.split("#")[0]))
    if not safe(target):
        return unknown("invalid reference")
    if target in files or target in r.get("_present", []):
        return compare(True, True)
    if target in r.get("_missing", []):
        return compare(False, True)
    return unknown("no verified tree entry")
