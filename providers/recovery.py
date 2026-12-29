"""Task-local checkpoints for stateless calls. No transcript or credentials stored."""

from contextvars import ContextVar
from urllib.error import HTTPError, URLError
import json
import time
from verification.evidence import digest
from . import deepseek

task = ContextVar("remote_task", default=None)


class Cooling(RuntimeError):
    def __init__(self, until):
        self.until = until


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS remote_steps(
        repo TEXT, task TEXT, fingerprint TEXT, answer TEXT, expires REAL,
        PRIMARY KEY(repo,task,fingerprint))""")
    with db:
        db.execute("DELETE FROM remote_steps WHERE expires<=?", (time.time(),))


def checkpoint(db, repo, cid, key):
    row = db.execute(
        "SELECT answer FROM remote_steps WHERE repo=? AND task=? AND fingerprint=? AND expires>?",
        (repo, cid, key, time.time()),
    ).fetchone()
    if row:
        return json.loads(row[0])


def account(stats, meter, tokens):
    if stats is None:
        return
    if not {"input_tokens", "output_tokens"} <= tokens.keys():
        stats["unknown_usage"] = True
    for k, v in tokens.items():
        stats[k] = stats.get(k, 0) + v
        meter[k] = meter.get(k, 0) + v


def check_cooldown(db, provider):
    row = db.execute("SELECT until FROM cooldown WHERE scope=?", (provider,)).fetchone()
    if row and row[0] > time.time():
        raise Cooling(row[0])


def pause(db, provider, delay):
    until = time.time() + max(1, delay)
    with db:
        db.execute(
            "INSERT INTO cooldown VALUES(?,?) ON CONFLICT(scope) DO UPDATE SET until=max(until,excluded.until)",
            (provider, until),
        )
    return until


def invoke(item, prompt, schema, timeout, start, stats, meter, stage):
    scope = task.get()
    if scope:
        db, repo, cid, plan = scope
        key = digest(
            [
                "6.8",
                plan,
                item,
                stage,
                schema,
                (deepseek.ROOT / schema).read_text(),
                prompt,
            ]
        )
        cached = checkpoint(db, repo, cid, key)
        if cached is not None:
            if meter is not None:
                meter["reused"] = meter.get("reused", 0) + 1
            return cached
        provider = "deepseek:" + item["credential_ref"]
        check_cooldown(db, provider)
    for attempt in range(2):
        timeout()
        start()
        try:
            answer, tokens = deepseek.invoke(item, prompt, schema, timeout)
        except deepseek.CredentialError:
            if scope:
                pause(db, provider, 300)
            raise
        except HTTPError as exc:
            if exc.code == 429 and scope:
                hint = (exc.headers or {}).get("Retry-After", "")
                delay = (
                    int(hint)
                    if hint.isascii() and hint.isdigit() and len(hint) <= 8
                    else 60
                )
                raise Cooling(pause(db, provider, delay)) from None
            if exc.code not in (408, 500, 502, 503, 504):
                raise
            account(stats, meter, {})
            if attempt:
                raise
        except (deepseek.InvalidResponse, TimeoutError, URLError) as exc:
            account(stats, meter, getattr(exc, "tokens", {}))
            if attempt:
                raise
            if isinstance(exc, deepseek.InvalidResponse):
                prompt = (
                    "上次响应未通过校验。严格遵守指定 JSON Schema，禁止代码围栏和附加字段。\n"
                    + prompt
                )
        else:
            account(stats, meter, tokens)
            if scope:
                with db:
                    db.execute(
                        "INSERT OR REPLACE INTO remote_steps VALUES(?,?,?,?,?)",
                        (
                            repo,
                            cid,
                            key,
                            json.dumps(answer, ensure_ascii=False),
                            time.time() + 86400,
                        ),
                    )
            return answer
        if meter is not None:
            meter["retries"] = meter.get("retries", 0) + 1
        timeout()


def restore_usage(db, repo, cid, stats):
    """Carry billed calls and reserved verification usage across queue retries."""
    row = db.execute(
        "SELECT data FROM telemetry WHERE repo=? AND task_id=?", (repo, cid)
    ).fetchone()
    if not row:
        return
    prior = json.loads(row[0])
    for field in (
        "calls",
        "input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "reasoning_output_tokens",
        "unknown_usage",
        "stages",
        "providers",
    ):
        if field in prior:
            stats[field] = prior[field]
    stats["prior_ms"] = prior.get("elapsed_ms", 0)
