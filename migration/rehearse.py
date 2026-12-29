"""Read-only rehearsal using private, short-lived copies, with no service startup."""

import argparse
from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from .tools import run, readonly, manifest


def rehearse(source):
    with TemporaryDirectory() as tmp:
        original, new, rollback = [
            Path(tmp) / (name + ".sqlite") for name in ("original", "new", "rollback")
        ]
        before = run("freeze", source, original)
        run("prepare", original, new)
        after = run("verify", original, new)
        if before != after:
            raise ValueError("inventory changed")
        run("export_v6", new, rollback)
        with closing(readonly(original)) as src, closing(readonly(rollback)) as dst:
            if manifest(src) != manifest(dst) or dst.execute(
                "pragma user_version"
            ).fetchone() != (6,):
                raise ValueError("rollback mismatch")
        return dict(inventory=before, migration_verified=True, rollback_verified=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    print(json.dumps(rehearse(parser.parse_args().source), sort_keys=True))
