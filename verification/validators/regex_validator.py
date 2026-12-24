import ast
import re
from verification.evidence import compare, unknown


def validate(r, files):
    if r.get("dialect", "python") != "python":
        return unknown("unsupported dialect")
    text = files[r["path"]]
    if r.get("op") == "compile" and "line" in r:
        calls = [
            n
            for n in ast.walk(ast.parse(text))
            if isinstance(n, ast.Call)
            and n.lineno == r["line"]
            and isinstance(n.func, ast.Attribute)
            and isinstance(n.func.value, ast.Name)
            and n.func.value.id == "re"
            and n.func.attr in ("compile", "search", "match")
        ]
        if len(calls) != 1:
            return unknown("ambiguous regex call")
        call = calls[0]
        if call.keywords or len(call.args) != (1 if call.func.attr == "compile" else 2):
            return unknown("unsupported arguments or flags")
        arg = call.args[0]
        if (
            not isinstance(arg, ast.Constant)
            or not isinstance(arg.value, str)
            or len(arg.value) > 512
        ):
            return unknown("dynamic or oversized pattern")
        pattern = arg.value
        if "pattern" in r and r["pattern"] != pattern:
            return unknown("pattern does not match the cited line")
    else:
        pattern = r["pattern"]
        if not pattern or len(pattern) > 512 or pattern not in text:
            return unknown("pattern unverified")
    if not isinstance(pattern, str):
        return unknown("pattern unverified")
    if r.get("op") == "compile":
        try:
            re.compile(pattern)
        except re.error:
            return compare(False, True)
        return compare(True, True)
    return compare(bool(re.search(pattern, r["input"])), r["expected"])
