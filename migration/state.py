"""Versioned business state. tasks remains the authoritative journal."""

import json
from uuid import UUID
from verification.evidence import digest

VERSION = 7
LEGACY = "legacy-codex"
TABLES = [
    """CREATE TABLE review_heads(repo TEXT,pr INTEGER,current_rev INTEGER,current_task TEXT,
 last_round INTEGER,baseline_task TEXT,generation INTEGER,PRIMARY KEY(repo,pr))""",
    """CREATE TABLE review_revisions(repo TEXT,pr INTEGER,rev INTEGER,task_id TEXT,parent_rev INTEGER,
 head TEXT,base TEXT,state_digest TEXT,summary_json TEXT,provider TEXT,model TEXT,
 PRIMARY KEY(repo,pr,rev), UNIQUE(repo,task_id))""",
    """CREATE TABLE agent_bindings(repo TEXT,pr INTEGER,generation INTEGER,provider_key TEXT,
 native_id TEXT,work_ref TEXT,synced_rev INTEGER,last_task TEXT,status TEXT,input_tokens INTEGER,
 PRIMARY KEY(repo,pr,generation,provider_key))""",
    """CREATE TABLE migration_log(source_version INTEGER,target_version INTEGER PRIMARY KEY,
 manifest_digest TEXT,verified_at TEXT DEFAULT CURRENT_TIMESTAMP)""",
    """CREATE VIEW review_sessions AS SELECT h.*,r.head,r.base,r.provider,r.model FROM review_heads h
 JOIN review_revisions r ON (r.repo,r.pr,r.rev)=(h.repo,h.pr,h.current_rev)""",
]


def head(db, repo, pr):
    return db.execute(
        "SELECT current_rev,current_task,last_round,baseline_task,generation FROM review_heads WHERE repo=? AND pr=?",
        (repo, pr),
    ).fetchone() or (0, None, 0, None, 0)


def native(value):
    try:
        return str(UUID(value)) if isinstance(value, str) else None
    except ValueError:
        return None


def record(db, repo, task):
    row = db.execute(
        """SELECT pr,cmd,sha,base,baseline,review_json,session_id FROM tasks
        WHERE repo=? AND task_id=? AND status='done'""",
        (repo, task),
    ).fetchone()
    if not row:
        return
    pr, cmd, sha, base, baseline, raw, sid = row
    if sid and not raw and cmd in ("review", "review fresh", "recheck", "incremental"):
        raise ValueError("native thread without structured review")
    if not raw and not baseline:
        return
    rev, current, last, anchor, generation = head(db, repo, pr)
    if baseline or (baseline is None and raw and cmd in ("review", "recheck")):
        anchor = task
    if raw:
        state = json.loads(raw)
        if (
            not isinstance(state, dict)
            or type(state.get("round")) is not int
            or state["round"] <= last
        ):
            raise ValueError("invalid or unordered review rounds")
        if state.get("head", sha) != sha or state.get("base", base) != base:
            raise ValueError("snapshot mismatch")
        if state.get("work_id") and not native(state["work_id"]):
            raise ValueError("unsafe workspace identifier")
        if not isinstance(state.get("open"), dict) or not all(
            isinstance(state.get(field, {}), dict)
            for field in (
                "anchors",
                "archive",
                "checks",
                "signatures",
                "origins",
                "roots",
            )
        ):
            raise ValueError("invalid review memory")
        if any(
            not isinstance(entry, dict) or "status" not in entry
            for field in ("archive", "checks")
            for entry in state.get(field, {}).values()
        ):
            raise ValueError("invalid history status")
        last = state["round"]
        if cmd not in ("incremental", "review fresh") or baseline == 1:
            if state.get("parent_rev", rev) != rev:
                raise ValueError("stale review parent")
            generation += int(cmd == "review fresh")
            rev += 1
            current = task
            summary = {k: v["status"] for k, v in state.get("checks", {}).items()}
            provider = state.get("provider_key", LEGACY)
            db.execute(
                "INSERT INTO review_revisions VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    repo,
                    pr,
                    rev,
                    task,
                    rev - 1,
                    sha,
                    base,
                    digest(state),
                    json.dumps(summary),
                    provider,
                    state.get("model", "codex"),
                ),
            )
            identity = native(sid)
            if (
                identity
                and db.execute(
                    "SELECT 1 FROM agent_bindings WHERE native_id=? AND (repo!=? OR pr!=?)",
                    (identity, repo, pr),
                ).fetchone()
            ):
                raise ValueError("shared native session across PRs")
            metric = db.execute(
                "SELECT data FROM telemetry WHERE repo=? AND task_id=?", (repo, task)
            ).fetchone()
            stages = json.loads(metric[0]).get("stages", {}) if metric else {}
            used = sum(
                stages.get(k, {}).get("input_tokens", 0)
                for k in ("review", "supplement", "incremental")
            )
            db.execute(
                "INSERT OR REPLACE INTO agent_bindings VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    repo,
                    pr,
                    generation,
                    provider,
                    identity,
                    state.get("work_id"),
                    rev,
                    task,
                    "ready" if identity else "stateless",
                    used,
                ),
            )
    db.execute(
        "INSERT OR REPLACE INTO review_heads VALUES(?,?,?,?,?,?,?)",
        (repo, pr, rev, current, last, anchor, generation),
    )


def initialize(db, manifest="new"):
    source = db.execute("PRAGMA user_version").fetchone()[0]
    if source == VERSION:
        return
    if source != 6:
        raise ValueError("expected V6 database")
    with db:
        db.execute("BEGIN IMMEDIATE")
        for statement in TABLES:
            db.execute(statement)
        seen = {}
        for repo, task, pr, sid in db.execute(
            "SELECT repo,task_id,pr,session_id FROM tasks WHERE status='done' ORDER BY completed,rowid"
        ):
            identity = native(sid)
            if identity and seen.setdefault(identity, (repo, pr)) != (repo, pr):
                raise ValueError("ambiguous native session")
            record(db, repo, task)
        db.execute(
            "INSERT INTO migration_log(source_version,target_version,manifest_digest) VALUES(6,7,?)",
            (manifest,),
        )
        db.execute("PRAGMA user_version=7")


def binding(db, repo, pr, key, allow_legacy):
    rev, _, last, _, generation = head(db, repo, pr)
    row = db.execute(
        """SELECT native_id,synced_rev,status,input_tokens,provider_key FROM agent_bindings
        WHERE repo=? AND pr=? AND generation=? AND provider_key IN (?,?)
        ORDER BY provider_key=? DESC LIMIT 1""",
        (repo, pr, generation, key, LEGACY if allow_legacy else key, key),
    ).fetchone()
    sid, synced, status, used, selected = row or (None, 0, "none", 0, key)
    if status != "ready" or not native(sid) or not 0 < synced <= rev:
        sid, synced = None, 0
    if (
        sid
        and not db.execute(
            """SELECT 1 FROM review_revisions r JOIN tasks t
        ON r.repo=t.repo AND r.task_id=t.task_id WHERE r.repo=? AND r.pr=? AND r.rev=?
        AND r.provider=? AND t.pr=? AND t.session_id=? AND t.status='done'""",
            (repo, pr, synced, selected, pr, sid),
        ).fetchone()
    ):
        sid, synced = None, 0
    changes = {}
    for (raw,) in db.execute(
        """SELECT summary_json FROM review_revisions
       WHERE repo=? AND pr=? AND rev>? AND rev<=? ORDER BY rev""",
        (repo, pr, synced, rev),
    ):
        changes.update(json.loads(raw))
    return rev, last, sid, used, changes, selected, generation
