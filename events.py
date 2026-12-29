"""One durable task per normalized command on a platform comment."""

import hashlib
import json
import re
from datetime import datetime, timezone, timedelta
from urllib.error import HTTPError


def command(name, body):
    m = re.fullmatch(
        "@"
        + re.escape(name)
        + r"(?:[ \t]+(review(?:[ \t]+fresh)?|recheck|help|incremental|score|summary))?",
        (body or "").strip(),
        re.I,
    )
    return m and " ".join((m.group(1) or "review").lower().split())


def instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def migrate(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        version=db.execute("PRAGMA user_version").fetchone()[0]
        if version==7:
            return
        if version > 7:
            raise RuntimeError("newer database schema")
        if "task_id" not in {x[1] for x in db.execute("pragma table_info(tasks)")}:
            # Preserve old marker IDs, row order, and every stored receipt.
            db.execute("DROP VIEW IF EXISTS pr_sessions")
            db.execute("ALTER TABLE tasks RENAME TO tasks_v5")
            cols = list(db.execute("pragma table_info(tasks_v5)"))
            spec = ",".join(f'"{x[1]}" {x[2]}' + (" DEFAULT " + x[4] if x[4] else "") for x in cols)
            db.execute(f"""CREATE TABLE tasks({spec},task_id TEXT NOT NULL,
                PRIMARY KEY(repo,task_id), UNIQUE(repo,cid,cmd))""")
            db.execute("INSERT INTO tasks SELECT *,cid FROM tasks_v5 ORDER BY rowid")
            if db.execute(
                "select (select count(*) from tasks) != (select count(*) from tasks_v5)"
            ).fetchone()[0]:
                raise RuntimeError("migration mismatch")
            db.execute("DROP TABLE tasks_v5")
        db.execute("""CREATE TABLE IF NOT EXISTS observations(
            repo TEXT, pr INTEGER, cid TEXT, author TEXT, updated REAL, digest TEXT, cmd TEXT,
            PRIMARY KEY (repo,pr,cid))""")
        db.execute("""CREATE TABLE IF NOT EXISTS telemetry(
            repo TEXT, task_id TEXT, data TEXT, PRIMARY KEY(repo,task_id))""")
        db.execute("PRAGMA user_version=6")


def poll(twin, repo):
    db = twin.db
    now = datetime.now(timezone.utc)
    with db:
        db.execute(
            "INSERT OR IGNORE INTO scans VALUES(?,?,?,?)",
            (repo.key, now.isoformat(), now.isoformat(), "{}"),
        )
    start, since, raw = db.execute(
        "SELECT start,since,cursors FROM scans WHERE repo=?", (repo.key,)
    ).fetchone()
    cursors = json.loads(raw)
    edits = twin.opts["detect_comment_edits"]
    if edits:
        cursors.setdefault("edit_epoch", now.timestamp())
    else:
        cursors.pop("edit_epoch", None)
    lookback = twin.opts["comment_lookback_minutes"] * 60
    cursors["window"] = lookback if edits else 0
    observations, batch, revisions = {}, [], {}
    for n, row in repo.scan(since if repo.github else start, cursors):
        author = str((row.get("user") or {}).get("id"))
        if repo.allowed != {"*"} and author not in repo.allowed:
            continue
        cid = str(row["id"])
        key = (repo.key, n, cid)
        created = instant(row["created_at"])
        updated = instant(row.get("updated_at") or row["created_at"])
        cmd = command(twin.name, row.get("body"))
        digest = hashlib.sha256((cmd or "").encode()).hexdigest()
        prev = (
            observations.get(key)
            or db.execute(
                "SELECT author,updated,digest,cmd FROM observations WHERE repo=? AND pr=? AND cid=?",
                key,
            ).fetchone()
        )
        if prev and (prev[0] != author or prev[1] > updated):
            continue
        if prev and prev[1] == updated and prev[2] == digest:
            continue
        changed = updated > created or bool(prev and prev[3] != cmd)
        if changed and not edits:
            continue
        if changed and updated < max(cursors["edit_epoch"], now.timestamp() - lookback):
            continue
        if row.get("_revisit") and not prev and not changed and created < cursors.get("edit_epoch", 0):
            continue
        if not changed and created < instant(start):
            continue
        observations[key] = (author, updated, digest, cmd)
        if not cmd or (prev and prev[3] == cmd):
            continue
        known = [
            x[0] for x in db.execute("SELECT cmd FROM tasks WHERE repo=? AND cid=?", (repo.key, cid))
        ]
        if cmd in known or (known and not edits):
            continue
        task = (
            cid
            if not known
            else "v6-" + hashlib.sha256(json.dumps([repo.key, n, cid, cmd]).encode()).hexdigest()
        )
        sha, base = row.get("_head"), row.get("_base")
        if not sha and cmd != "help":
            if n not in revisions:
                try:
                    head = repo.head(n)
                except HTTPError as exc:
                    if repo.github and exc.code == 404:
                        continue
                    raise
                revisions[n] = head, getattr(repo, "snapshot", {}).get("base")
            sha, base = revisions[n]
            if not sha:
                continue
        batch.append((updated, (repo.key, cid, n, cmd, author, sha, base, task)))
    with db:
        for key, values in observations.items():
            db.execute("INSERT OR REPLACE INTO observations VALUES(?,?,?,?,?,?,?)", key + values)
        for _, row in sorted(batch, key=lambda x: x[0]):
            if observations[row[0], row[2], row[1]][3] == row[3]:
                db.execute(
                    """INSERT OR IGNORE INTO tasks(repo,cid,pr,cmd,author,sha,base,task_id)
                              VALUES(?,?,?,?,?,?,?,?)""",
                    row,
                )
        watermark = (now - timedelta(seconds=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
        db.execute(
            "UPDATE scans SET since=?,cursors=? WHERE repo=?",
            (watermark, json.dumps(cursors), repo.key),
        )


def current(twin, repo, n, task, cmd):
    row = twin.db.execute(
        """SELECT t.cid,t.author,o.cmd FROM tasks t LEFT JOIN observations o
        ON o.repo=t.repo AND o.pr=t.pr AND o.cid=t.cid WHERE t.repo=? AND t.task_id=?""",
        (repo.key, task),
    ).fetchone()
    if not row:
        return True
    cid, author, seen = row
    if (
        seen != cmd
        and twin.db.execute(
            "SELECT 1 FROM observations WHERE repo=? AND pr=? AND cid=?", (repo.key, n, cid)
        ).fetchone()
    ):
        return False
    if hasattr(repo, "current_comment"):
        item = repo.current_comment(n, cid)
        return bool(
            item and str(item["user"]["id"]) == author and command(twin.name, item["body"]) == cmd
        )
    return True
