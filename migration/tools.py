"""Read-only inventory and side-by-side V6 migration. Never open source for writing."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from . import state
from verification.evidence import digest

TABLES = ("tasks", "telemetry", "scans", "observations", "cooldown")


def readonly(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.execute("BEGIN")
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("integrity check failed")
    return db


def manifest(db):
    return digest(
        {
            t: [
                digest(row)
                for row in db.execute("SELECT rowid,* FROM " + t + " ORDER BY rowid")
            ]
            for t in TABLES
        }
    )


def inventory(db):
    rows = list(
        db.execute(
            "SELECT repo,pr,cmd,status,baseline,review_json,session_id,inline_json FROM tasks ORDER BY completed,rowid"
        )
    )
    current, anchors, ids, sent = {}, set(), set(), 0
    invalid_native = 0
    no_native = 0
    for repo, pr, cmd, status, baseline, raw, sid, plan in rows:
        sent += sum(i.get("state") == "sent" for i in json.loads(plan or "[]"))
        if status != "done":
            continue
        if baseline or (baseline is None and raw and cmd in ("review", "recheck")):
            anchors.add((repo, pr))
        if not raw:
            continue
        if sid:
            ids.add(sid)
            invalid_native += int(not state.native(sid))
        else:
            no_native += 1
        if cmd not in ("incremental", "review fresh") or baseline == 1:
            current[repo, pr] = json.loads(raw)
    return dict(
        tasks=len(rows),
        sessions=len(current),
        native_ids=len(ids),
        invalid_native=invalid_native,
        no_native=no_native,
        baselines=len(anchors),
        sent=sent,
        open=sum(len(v.get("open", {})) for v in current.values()),
        archive=sum(len(v.get("archive", {})) for v in current.values()),
    )


def verify(src, dst):
    if src.execute("pragma user_version").fetchone() != (6,) or dst.execute(
        "pragma user_version"
    ).fetchone() != (7,):
        raise ValueError("wrong database version")
    fingerprint = manifest(src)
    if fingerprint != manifest(dst) or dst.execute(
        "SELECT manifest_digest FROM migration_log WHERE target_version=7"
    ).fetchone() != (fingerprint,):
        raise ValueError("source or journal changed")
    if dst.execute("pragma foreign_key_check").fetchall():
        raise ValueError("foreign key mismatch")
    with closing(sqlite3.connect(":memory:")) as expected:
        src.backup(expected)
        state.initialize(expected, fingerprint)
        for table in ("review_revisions", "review_heads", "agent_bindings"):
            query = "SELECT * FROM " + table + " ORDER BY rowid"
            if expected.execute(query).fetchall() != dst.execute(query).fetchall():
                raise ValueError("projection mismatch: " + table)
    for repo, pr in src.execute("SELECT DISTINCT repo,pr FROM tasks"):
        row = src.execute(
            """SELECT task_id FROM tasks WHERE repo=? AND pr=? AND status='done' AND review_json IS NOT NULL
        AND (cmd NOT IN ('review fresh','incremental') OR baseline=1) ORDER BY completed DESC,rowid DESC LIMIT 1""",
            (repo, pr),
        ).fetchone()
        base = src.execute(
            """SELECT task_id FROM tasks WHERE repo=? AND pr=? AND status='done'
        AND (baseline=1 OR (baseline IS NULL AND cmd IN ('review','recheck') AND review_json IS NOT NULL))
        ORDER BY completed DESC,rowid DESC LIMIT 1""",
            (repo, pr),
        ).fetchone()
        _, active, _, anchor, _ = state.head(dst, repo, pr)
        if active != (row and row[0]) or anchor != (base and base[0]):
            raise ValueError("legacy pointer mismatch")
    return inventory(dst)


def export_v6(db):
    """Only export journals which the legacy session loader can actually resume."""
    if db.execute(
        "SELECT 1 FROM tasks WHERE status IN ('pending','running') LIMIT 1"
    ).fetchone():
        raise ValueError("drain the queue before exporting")
    if db.execute(
        "SELECT 1 FROM agent_bindings WHERE status='dirty' AND provider_key!=? LIMIT 1",
        (state.LEGACY,),
    ).fetchone():
        raise ValueError("uncertain thread state, use Codex compatibility mode")
    for (sid,) in db.execute(
        "SELECT session_id FROM tasks WHERE review_json IS NOT NULL"
    ):
        if not state.native(sid):
            raise ValueError(
                "V6 cannot load stateless history, use Codex compatibility mode"
            )
    for repo, pr, task, generation in db.execute(
        "SELECT repo,pr,current_task,generation FROM review_heads WHERE current_task IS NOT NULL"
    ):
        if not db.execute(
            "SELECT 1 FROM agent_bindings WHERE repo=? AND pr=? AND generation=? AND last_task=? AND status='ready'",
            (repo, pr, generation, task),
        ).fetchone():
            raise ValueError("current binding is not safe for V6")
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DROP VIEW review_sessions")
        for table in (
            "agent_bindings",
            "review_revisions",
            "review_heads",
            "migration_log",
        ):
            db.execute("DROP TABLE " + table)
        db.execute("PRAGMA user_version=6")


def run(action, source, target=None):
    if action not in ("inventory", "prepare", "verify", "freeze", "export_v6"):
        raise ValueError("unknown migration operation")
    with closing(readonly(source)) as src:
        if action == "inventory":
            return inventory(src)
        if (
            not target
            or target.resolve() == source.resolve()
            or target.is_symlink()
            or (target.exists() and target.samefile(source))
        ):
            raise ValueError("separate target required")
        if not target.exists() and any(
            Path(str(target) + suffix).exists()
            for suffix in ("-wal", "-shm", "-journal")
        ):
            raise ValueError("target has orphaned SQLite files")
        if action in ("freeze", "export_v6") and target.exists():
            raise FileExistsError("target already exists")
        if action in ("prepare", "freeze", "export_v6") and not target.exists():
            version = src.execute("pragma user_version").fetchone()[0]
            if (
                action == "prepare"
                and version != 6
                or action == "export_v6"
                and version != 7
            ):
                raise ValueError("wrong source version")
            if (
                action != "freeze"
                and src.execute(
                    "SELECT 1 FROM tasks WHERE status='running' LIMIT 1"
                ).fetchone()
            ):
                raise ValueError("running tasks")
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            import tempfile

            with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
                path = Path(tmp) / "prepared.sqlite"
                with closing(sqlite3.connect(path)) as dst:
                    src.backup(dst)
                    dst.execute("PRAGMA journal_mode=DELETE")
                    if action == "prepare":
                        state.initialize(dst, manifest(src))
                    elif action == "export_v6":
                        export_v6(dst)
                path.chmod(0o600)
                with closing(readonly(path)) as dst:
                    if action == "prepare":
                        result = verify(src, dst)
                    else:
                        if manifest(src) != manifest(dst):
                            raise ValueError("snapshot mismatch")
                        result = inventory(dst)
                os.link(path, target)
                return result
        with closing(readonly(target)) as dst:
            return verify(src, dst)


def main(action):
    os.umask(0o077)
    p = argparse.ArgumentParser()
    p.add_argument("--source", required=True, type=Path)
    p.add_argument("--target", required=action != "inventory", type=Path)
    p.add_argument("--report", type=Path)
    args = p.parse_args()
    result = json.dumps(run(action, args.source, args.target), sort_keys=True)
    if args.report:
        with args.report.open("x") as out:
            print(result, file=out)
    print(result)
