import ast
from verification.evidence import compare, unknown


def validate(r, files):
    doc = files[r["path"]]
    src = files[r["source"]]
    name = r["symbol"]
    if not name or name not in doc:
        return unknown("missing reference")
    if r["op"] == "pair":
        return compare(name in src, True)
    tree = ast.parse(src)
    if r["op"] == "cli":
        calls = [
            x
            for x in ast.walk(tree)
            if isinstance(x, ast.Call)
            and isinstance(x.func, ast.Attribute)
            and x.func.attr == "add_argument"
        ]
        found = [c for c in calls if name in [getattr(a, "value", None) for a in c.args]]
        if len(found) == 1 and "expected" in r:
            values = [ast.literal_eval(k.value) for k in found[0].keywords if k.arg == "default"]
            if len(values) == 1 and str(r["expected"]) in doc:
                return compare(values[0], r["expected"])
        if found:
            return compare(True, True)
        return unknown("CLI may use another parser")
    if r["op"] == "environment":
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and ast.unparse(node.func) in ("os.getenv", "os.environ.get")
                and node.args
            ):
                if getattr(node.args[0], "value", None) == name:
                    return compare(True, True)
            if (
                isinstance(node, ast.Subscript)
                and ast.unparse(node.value) == "os.environ"
                and getattr(node.slice, "value", None) == name
            ):
                return compare(True, True)
        return unknown("cannot exclude dynamic environment reads")
    if r["op"] == "signature":
        for fn in tree.body:
            if isinstance(fn, ast.FunctionDef) and fn.name == name and not fn.decorator_list:
                if r["parameter"] not in doc or fn.args.kwarg:
                    return unknown("dynamic signature")
                return compare(
                    r["parameter"] in [a.arg for a in fn.args.args + fn.args.kwonlyargs], True
                )
    return unknown("unsupported documentation check")
