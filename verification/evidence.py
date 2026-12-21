import hashlib
import json


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def compare(actual, expected):
    return dict(
        result="refuted" if actual == expected else "confirmed", actual=actual, expected=expected
    )


def unknown(reason):
    return dict(result="inconclusive", reason=reason)
