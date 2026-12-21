"""Isolated worker. Only repository-maintained validators can run here."""

import json
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from verification.validators import (
    yaml_validator,
    regex_validator,
    python_ast,
    precommit,
    file_reference,
    documentation,
    dependency,
    operator_contract,
)
from verification.workspace import source
from verification.evidence import unknown

REGISTRY = dict(
    yaml=yaml_validator,
    regex=regex_validator,
    python=python_ast,
    precommit=precommit,
    reference=file_reference,
    documentation=documentation,
    dependency=dependency,
    operator=operator_contract,
)


def evaluate(r, files):
    try:
        source(r, files)
        result = REGISTRY[r["validator"]].validate(r, files)
        if len(json.dumps(result)) > 2048:
            return unknown("output limit")
        return result
    except (KeyError, NotImplementedError, IndexError, TypeError, SyntaxError, ValueError):
        return unknown("unsupported or missing input")
    except Exception as exc:
        return dict(result="error", reason=type(exc).__name__)


if __name__ == "__main__":
    import resource

    resource.setrlimit(resource.RLIMIT_CPU, (5, 6))
    data = json.load(sys.stdin)
    print(json.dumps(evaluate(data["request"], data["files"])))
