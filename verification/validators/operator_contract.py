from math import prod
from verification.evidence import compare, unknown


def validate(r, files):
    # A witness for a specified contract only. Never infer device behavior from arithmetic.
    op = r["op"]
    if op == "symbol":
        return compare(
            r["symbol"] in files[r["source"]], r["symbol"] in files[r["path"]]
        )
    if op == "marker":
        line = files[r["path"]].splitlines()[r["line"] - 1]
        if r["symbol"] in line:
            return dict(
                result="inconclusive", actual=r["symbol"], reason="source marker only"
            )
        return unknown("missing marker")
    args = r["values"]
    if not 1 <= len(args) <= 16 or any(
        type(x) != int or not 0 < x <= 2**40 for x in args
    ):
        return unknown("invalid dimensions")
    if op == "tail":
        total, size = args
        return compare(total // size * size, total)
    if op == "align":
        return compare(args[0] % args[1], 0)
    if op == "capacity":
        return compare(prod(args[:-1]) <= args[-1], True)
    if op == "shape":
        return compare(prod(args), r["expected"])
    if op == "arity":
        return compare(args[0], args[1])
    return unknown("unsupported contract")
