import re


def safe(path):
    return (
        isinstance(path, str)
        and 0 < len(path) <= 512
        and not re.search(r"[\x00-\x1f\\:%?#]", path)
        and all(x not in ("", ".", "..", ".git") for x in path.split("/"))
    )


def source(request, files):
    p = request["path"]
    if not safe(p) or p not in files:
        raise ValueError("source unavailable")
    return files[p]
