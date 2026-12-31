"""Local only. No event polling, publication or production state transitions."""

import argparse
import copy
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import agent
import archive_review as archive
import context
import review_memory
from options import options
from platforms import Repo
from twin import Twin


def run_saved(rec, replay, cli="auto", git_dir=None):
    d = copy.deepcopy(rec["data"])
    if rec.get("sync") or d.get("command") == "incremental" or d.get("focused"):
        raise ValueError("需要历史增量状态，请使用完整快照")
    if replay and ("answer" not in rec or any("reply" not in c for c in rec["calls"])):
        raise ValueError("任务记录不完整，无法严格回放")
    opts = options()
    opts.update(rec["options"])
    if not replay and git_dir and opts["investigation"]:
        from evidence_tools import Store

        d["_tools"] = Store(git_dir, d)
    elif "research" in rec:
        from evidence_tools import RecordedStore

        d["_tools"] = RecordedStore(rec["research"], d)
    mem = review_memory.Memory(
        Path("."),
        rec.get("previous", {}) if replay else {},
        ephemeral=True,
        fresh=rec.get("fresh", True) if replay else True,
        opts=opts,
    )
    if replay:
        mem.last_round = rec.get("last_round", 0)
        mem.receipts = {tuple(k): v for k, v in rec.get("receipts", [])}
    else:
        d["command"] = "review fresh"
    stats = dict(calls=0, max_model_calls=opts["max_model_calls"], token_budget=opts["token_budget"])
    tokens = [
        (v, v.set(value))
        for v, value in (
            (agent.usage, stats),
            (review_memory.current, mem),
            (archive.active, dict(playback=iter(rec["calls"])) if replay else None),
        )
    ]
    try:
        if "index" in rec:

            def read(repo, name, ref, limit):
                text = rec["sources"].get(ref, {}).get(name)
                if text is None or len(text.encode()) > limit:
                    raise ValueError("快照无此材料")
                return text

            repo = SimpleNamespace(api=None, github=d["repository"].startswith("github:"))
            ctx = d["context"]
            with (
                patch.object(context, "pinned_files", side_effect=ValueError),
                patch.object(context, "audit_changes", return_value=ctx.get("tree_audit")),
                patch.object(context, "tree", return_value=rec["index"]),
                patch.object(context, "read", read),
            ):
                d["context"] = context.collect(
                    repo, d, opts, {} if mem.fresh else mem.previous, ctx["related"]
                )
                text = agent.review(d, cli)
        else:
            text = agent.review(d, cli)
        if replay and (next(archive.active.get()["playback"], None) or text != rec["answer"]):
            raise ValueError("回放裁决发生变化")
        return text
    finally:
        for v, t in reversed(tokens):
            v.reset(t)


def live(cfg, index, number, output):
    repo = Repo(cfg["repositories"][index])
    head = repo.head(number)
    if not head:
        raise ValueError("PR 不可用")
    opts = options(cfg)
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "dry.sqlite"
        bot = Twin(
            db, cfg["name"], False, lambda d: agent.review(d, cfg.get("codex", "auto")), config=cfg
        )
        stats = dict(
            calls=0, max_model_calls=opts["max_model_calls"], token_budget=opts["token_budget"]
        )
        token = agent.usage.set(stats)
        import time

        end = agent.deadline.set(time.monotonic() + cfg.get("scheduler", {}).get("task_timeout", 1200))
        try:
            meta = repo.snapshot
            print("Reviewing", repo.key, number, head, meta.get("base"), flush=True)
            digest, related = bot.materials(repo, "review fresh", meta)
            with archive.capture(output, "dry-" + str(number), opts):
                text = bot.generate(repo, number, "review fresh", head, meta, related)[0]
            if (
                repo.head(number) != head
                or bot.materials(repo, "review fresh", repo.snapshot)[0] != digest
            ):
                raise RuntimeError("PR 已更新，验收结果作废")
            print(
                "Model calls",
                stats["calls"],
                "tokens",
                stats.get("input_tokens", 0) + stats.get("output_tokens", 0),
                flush=True,
            )
            return text
        finally:
            agent.deadline.reset(end)
            agent.usage.reset(token)
            bot.db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["live", "fresh", "replay"])
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    parser.add_argument("--repo", type=int, default=0)
    parser.add_argument("--pr", type=int)
    parser.add_argument("--task")
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--git-dir", type=Path)
    args = parser.parse_args()
    if args.mode == "live":
        if not args.pr:
            parser.error("--pr required")
        print(live(json.loads(args.config.read_text()), args.repo, args.pr, Path("dry.sqlite")))
    else:
        file = args.snapshot
        if not file:
            root = archive.folder(args.config.with_suffix(".live.sqlite"))
            matches = [p for p in root.glob("*.json") if json.loads(p.read_text())["task"] == args.task]
            if len(matches) != 1:
                parser.error("请通过 --snapshot 指定唯一快照")
            file = matches[0]
        print(run_saved(json.loads(file.read_text()), args.mode == "replay", git_dir=args.git_dir))
