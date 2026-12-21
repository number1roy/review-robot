import ast
from verification.evidence import compare, unknown


def validate(r, files):
    op = r["op"]
    try:
        tree = ast.parse(files[r["path"]])
    except SyntaxError:
        return unknown("syntax or Python version mismatch")
    if op == "syntax":
        return compare(True, True)
    name = r["symbol"]
    nodes = list(ast.walk(tree))
    if op in ("call", "import"):
        names = (
            [ast.unparse(x.func) for x in nodes if isinstance(x, ast.Call)]
            if op == "call"
            else [a.name for x in nodes if isinstance(x, (ast.Import, ast.ImportFrom)) for a in x.names]
        )
        return compare(name in names, r["expected"])
    defs = [
        x
        for x in nodes
        if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and x.name == name
    ]
    if op == "definition":
        return compare(bool(defs), r["expected"])
    if len(defs) != 1:
        return unknown("ambiguous symbol")
    fn = defs[0]
    if op == "docstring":
        return compare(bool(ast.get_docstring(fn)), r["expected"])
    if op == "decorator":
        return compare(r["decorator"] in [ast.unparse(x) for x in fn.decorator_list], r["expected"])
    if op == "arity" and fn in tree.body and not fn.decorator_list:
        calls = [
            x
            for x in nodes
            if isinstance(x, ast.Call)
            and isinstance(x.func, ast.Name)
            and x.func.id == name
            and x.lineno == r["line"]
        ]
        if len(calls) != 1 or any(
            isinstance(x, ast.Name)
            and x.id == name
            and isinstance(x.ctx, ast.Store)
            or isinstance(x, ast.arg)
            and x.arg == name
            for x in nodes
        ):
            return unknown("dynamic binding")
        call = calls[0]
        args = fn.args
        if (
            args.vararg
            or args.kwarg
            or any(isinstance(a, ast.Starred) for a in call.args)
            or any(k.arg is None for k in call.keywords)
        ):
            return unknown("variadic arguments")
        pos = [a.arg for a in args.posonlyargs + args.args]
        required = set(pos[: len(pos) - len(args.defaults)])
        required.update(a.arg for a, v in zip(args.kwonlyargs, args.kw_defaults) if v is None)
        keywords = {k.arg for k in call.keywords}
        given = set(pos[: len(call.args)])
        valid = (
            len(call.args) <= len(pos)
            and not given & keywords
            and keywords <= {a.arg for a in args.args + args.kwonlyargs}
            and required <= given | keywords
        )
        return compare(valid, True)
    return unknown("unsupported Python check")
