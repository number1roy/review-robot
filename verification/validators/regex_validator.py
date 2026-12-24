import re
from verification.evidence import compare, unknown


def validate(r, files):
    if r.get("dialect", "python") != "python":
        return unknown("unsupported dialect")
    pattern = r["pattern"]
    if not pattern or len(pattern) > 512 or pattern not in files[r["path"]]:
        return unknown("pattern unverified")
    if r.get("op") == "compile":
        try:
            re.compile(pattern)
        except re.error:
            return compare(False, True)
        return compare(True, True)
    return compare(bool(re.search(pattern, r["input"])), r["expected"])
