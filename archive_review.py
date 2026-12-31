"""Private, task-scoped recordings. No service config, credentials or DB copies."""

import contextlib
import copy
import json
import logging
import os
import tempfile
import threading
import time
import uuid
from contextvars import ContextVar
from pathlib import Path


class PlaybackMismatch(Exception):
    pass


active = ContextVar("recording", default=None)
lock = threading.Lock()


def folder(db):
    return Path(db).resolve().parent / ".review-archive" / Path(db).name


def save(root, record, opts):
    limit = opts["snapshot_mb"] * 1024**2
    raw = json.dumps(record, ensure_ascii=False).encode()
    if len(raw) > limit:
        raise ValueError("oversized recording")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.resolve() != root:
        raise ValueError("unsafe recording directory")
    with lock:
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as stream:
            stream.write(raw)
        os.replace(stream.name, root / (uuid.uuid4().hex + ".json"))
        used = 0
        cutoff = time.time() - 86400 * opts["snapshot_days"]
        for f in sorted(root.glob("*.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True):
            info = f.stat()
            used += info.st_size
            if info.st_mtime < cutoff or used > limit:
                f.unlink()


@contextlib.contextmanager
def capture(db, task, opts):
    if str(db) == ":memory:" or not opts["record_reviews"]:
        yield
        return
    import adjudication
    import rules

    rec = dict(
        task=str(task),
        version=adjudication.VERSION,
        skill=rules.LOCK["commit"],
        options=opts,
        sources={},
        calls=[],
    )
    token = active.set(rec)
    try:
        yield
    finally:
        active.reset(token)
        if "data" in rec:
            try:
                import agent

                rec["stats"] = agent.usage.get()
                save(folder(db), rec, opts)
            except (OSError, ValueError, TypeError):
                logging.warning("无法保存本次回放快照")


def index(entries, complete):
    rec = active.get()
    if rec is not None:
        rec["index"] = [entries, complete]


def source(path, ref, text):
    rec = active.get()
    if rec is not None:
        rec.setdefault("sources", {}).setdefault(ref, {})[path] = text


def start(data, memory):
    rec = active.get()
    if rec is not None:
        rec["sync"] = bool(data.get("_sync"))
        rec["data"] = copy.deepcopy({k: v for k, v in data.items() if not k.startswith("_")})
        if memory:
            rec.update(
                previous=copy.deepcopy(memory.previous),
                fresh=memory.fresh,
                last_round=memory.last_round,
                receipts=list(memory.receipts.items()),
            )


def finish(text, data):
    rec = active.get()
    if rec is not None:
        if data.get("_tools"):
            rec["research"] = data["_tools"].history
        rec.update(answer=text, quality=data.get("_quality", {}))


def model(prompt, path, schema, run, stats):
    rec = active.get()
    if rec is None:
        return run(prompt, path, schema)
    if "playback" in rec:
        call = next(rec["playback"], None)
        if not call or call["schema"] != schema or call["prompt"] != prompt:
            raise PlaybackMismatch("回放请求与原任务不同，停止回放 " + schema)
        if stats is not None:
            stats.pop("_stage", None)
            stats.update(copy.deepcopy(call["usage"]))
        return copy.deepcopy(call["reply"])
    call = dict(prompt=prompt, schema=schema)
    rec["calls"].append(call)
    result = run(prompt, path, schema)
    call.update(
        reply=copy.deepcopy(result),
        usage={
            k: copy.deepcopy(v)
            for k, v in (stats or {}).items()
            if k
            in (
                "calls",
                "input_tokens",
                "output_tokens",
                "model",
                "stages",
                "verify_reserve",
                "main_estimate",
            )
        },
    )
    return result
