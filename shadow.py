"""Isolated model comparisons. Only the run --live subcommand can call a model."""

import argparse
from contextlib import ExitStack
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time

import agent
import delta
from options import options
from providers import codex_cli, recovery
from providers.router import Router
import review_memory
import rules
import snapshots
from verification.evidence import digest


def historical(root, repo, pr, base, head):
    if not all(re.fullmatch("[0-9a-f]{40}", s) for s in (head, base)):
        raise ValueError("full commit IDs required")
    merge = delta.git(root, "merge-base", base, head).decode().strip()
    files = delta.compare(root, merge, head)
    return snapshots.freeze(
        dict(
            repository=repo,
            pr=pr,
            command="review",
            head=head,
            snapshot=dict(base=base, merge_base=merge),
            files=files,
            skipped=0,
            context=dict(
                related=[],
                head={},
                before={},
                changed=[f["path"] for f in files],
                missing=[],
                unavailable=["diff-only"],
            ),
        )
    )


def cost(stats, prices):
    if not stats["calls"]:
        return 0.0
    if (
        not prices
        or stats.get("unknown_usage")
        or not {"input_tokens", "output_tokens"} <= stats.keys()
    ):
        return None
    cached = stats.get("cached_input_tokens", 0)
    if not 0 <= cached <= stats["input_tokens"]:
        return None
    return (
        (stats["input_tokens"] - cached) * prices[0]
        + cached * prices[1]
        + stats["output_tokens"] * prices[2]
    ) / 1_000_000


def experiment(cfg, alias):
    return digest(
        [
            cfg["agent"]["providers"][alias],
            options(cfg),
            cfg.get("prices", {}).get(alias),
            rules.LOCK["commit"],
            "6.8",
        ]
    )


def evaluate(sample, alias, cfg):
    key = snapshots.validate(sample)
    data = deepcopy(sample["data"])
    provider = cfg["agent"]["providers"][alias]
    if not re.fullmatch("[a-zA-Z0-9_-]+", alias):
        raise ValueError("invalid alias")
    plan = Router(
        dict(
            agent=dict(providers={alias: provider}, default=alias),
            codex=cfg.get("codex", "auto"),
        )
    )
    plan.select(data["repository"], data["command"])
    opts = options(cfg)
    stats = dict(
        calls=0,
        token_budget=opts["token_budget"],
        max_model_calls=opts["max_model_calls"],
    )
    prices = cfg.get("prices", {}).get(alias)
    if prices is not None and (
        not isinstance(prices, list)
        or len(prices) != 3
        or not all(
            type(x) in (int, float) and math.isfinite(x) and x >= 0 for x in prices
        )
    ):
        raise ValueError("prices must be three finite, nonnegative numbers")
    result = dict(
        case=key,
        experiment=experiment(cfg, alias),
        provider=alias,
        model=provider.get("model", "codex"),
        repository=data["repository"],
        pr=data["pr"],
        mode=data["command"],
        head=data["head"],
        stats=stats,
        skill=rules.LOCK["commit"],
    )
    started = time.monotonic()
    with TemporaryDirectory() as tmp, ExitStack() as stack:
        memory = review_memory.Memory(
            Path(tmp),
            deepcopy(sample["previous"]),
            opts=opts,
            fresh=data["command"] == "review fresh",
            last_round=sample["last_round"],
            sync=deepcopy(sample["sync"]),
        )
        for var, value in (
            (codex_cli.isolated, True),
            (recovery.task, None),
            (agent.usage, stats),
            (review_memory.current, memory),
            (agent.deadline, started + 1200),
        ):
            stack.callback(var.reset, var.set(value))
        try:
            text = plan.run(data, agent.review)
            record = memory.result
            ids = set(record["ids"].values())
            result.update(
                status="ok",
                answer=text,
                score=record["score"],
                ratings=memory.audit.get("rows", []),
                partial=record["partial"],
                checks={k: v["status"] for k, v in record["checks"].items()},
                roots={k: v for k, v in record["roots"].items() if v in ids},
                findings={k: record["open"][k] for k in sorted(ids)},
                anchors={k: v for k, v in record["anchors"].items() if k in ids},
                decisions=data.get("_quality", {}).get("counts", {}),
            )
        except Exception as exc:
            result.update(status="failed", error=type(exc).__name__)
            if stats["calls"]:
                stats["unknown_usage"] = True
    stats["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    result["cost"] = cost(stats, prices)
    return result


def compare(row, truth):
    # Resolve automatic fingerprints and explicit human aliases one-to-one.
    aliases = truth.get("aliases", {})
    roots = {}
    for root, ident in row["roots"].items():
        roots.setdefault(ident, []).append(root)
    found = []
    for ident in row["findings"]:
        hashes = sorted(roots.get(ident, []))
        canonical = {aliases[h] for h in hashes if h in aliases}
        if len(canonical) > 1:
            raise ValueError("ambiguous human label")
        found.append(
            next(
                iter(canonical), hashes[0] if hashes else row["provider"] + "-" + ident
            )
        )
    metrics = dict(duplicates=len(found) - len(set(found)), roots=set(found))
    if "expected" in truth:
        expected = set(truth["expected"])
        metrics.update(hits=len(expected.intersection(found)), expected=len(expected))
    if "checks" in truth:
        checks = truth["checks"]
        metrics.update(
            correct=sum(row["checks"].get(k) == v for k, v in checks.items()),
            total=len(checks),
            wrong_close=sum(
                v in ("open", "regressed")
                and row["checks"].get(k) in ("fixed", "obsolete", "false_positive")
                for k, v in checks.items()
            ),
        )
    return metrics


def ratio(a, b):
    return f"{a}/{b}" if b else "—"


def dimensions(row):
    by_label = {r["label"]: r["value"] for r in row.get("ratings", [])}
    if not by_label:
        # Initial preview results only stored the rendered five-row score table.
        for line in row.get("answer", "").splitlines()[:7]:
            cells = [x.strip() for x in line.strip("|").split("|")]
            if len(cells) == 3 and cells[2] in (
                "0/3",
                "1/3",
                "2/3",
                "3/3",
                "不适用",
                "待核实",
            ):
                by_label[cells[0]] = cells[2]
    values = {
        "NA": "不适用",
        "unknown": "待核实",
        **{str(i): f"{i}/3" for i in range(4)},
    }
    return [
        values.get(by_label.get(k), by_label.get(k, "—")) for k, _ in agent.DIMENSIONS
    ]


def report(rows, labels):
    lines = [
        "# 影子检视对比",
        "",
        "未标注的质量指标和未知费用用 — 表示。费用使用配置的统一币种。",
        "",
        "| PR | 模型 | 状态 | 分数 | 新意见 | 重复 | 命中/提出 | 命中/应查 | 复核正确 | 误关 | 待核实 | 调用 | 输入/输出 Token | 耗时 ms | 费用 |",
        "|" + "---|" * 15,
    ]
    groups = {}
    for row in rows:
        stats = row["stats"]
        price = row["cost"]
        fields = ["—"] * 8
        status = row.get("error", "ok")
        if row["status"] == "ok":
            status = "partial" if row["partial"] else "ok"
            m = compare(row, labels.get(row["case"], {}))
            fields = [
                row["score"] if row["score"] is not None else "—",
                len(row["findings"]),
                m["duplicates"],
                ratio(m["hits"], len(row["findings"])) if "hits" in m else "—",
                ratio(m["hits"], m["expected"]) if "hits" in m else "—",
                ratio(m["correct"], m["total"]) if "correct" in m else "—",
                m.get("wrong_close", "—"),
                list(row["checks"].values()).count("unknown"),
            ]
            groups.setdefault(row["case"], []).append(
                (row["provider"], m["roots"], row["score"])
            )
        tokens = "/".join(
            str(stats.get(x, "—")) for x in ("input_tokens", "output_tokens")
        )
        values = [
            f"{row['repository']} #{row['pr']} {row['mode']} {row['case'][:8]}",
            row["provider"],
            status,
            *fields,
            stats["calls"],
            tokens,
            stats["elapsed_ms"],
            "—" if price is None else f"{price:.6f}",
        ]
        lines.append("| " + " | ".join(str(v) for v in values) + " |")
    lines.extend(
        [
            "",
            "## 五维评级",
            "",
            "部分覆盖的单项评级仅供排查，仍以本轮是否给出总分为准。",
            "",
            "| 快照 | 模型 | " + " | ".join(k for k, _ in agent.DIMENSIONS) + " |",
            "|" + "---|" * 7,
        ]
    )
    for row in rows:
        if row["status"] == "ok":
            lines.append(
                "| "
                + " | ".join([row["case"][:8], row["provider"], *dimensions(row)])
                + " |"
            )
    lines.extend(
        [
            "",
            "## 同一快照的对比",
            "",
            "根因匹配仅表示指纹或人工标注一致，不能用于推断意见正确。",
        ]
    )
    for key, items in groups.items():
        for i, (a, x, s) in enumerate(items):
            for b, y, t in items[i + 1 :]:
                drift = abs(s - t) if s is not None and t is not None else "—"
                lines.append(
                    f"- {key[:8]} {a} / {b} 共同根因 {len(x & y)}，各自独有 {len(x - y)} / {len(y - x)}，评分差 {drift}"
                )
    return "\n".join(lines) + "\n"


def batch(samples, cfg, aliases, out, limit):
    if not 0 < len(aliases) == len(set(aliases)) or limit < 1:
        raise ValueError("invalid models or limit")
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    if out.is_symlink():
        raise ValueError("unsafe output directory")
    ceiling = cfg.get("shadow_cost_limit")
    if ceiling is not None and (
        type(ceiling) not in (int, float) or not math.isfinite(ceiling) or ceiling <= 0
    ):
        raise ValueError("invalid shadow_cost_limit")
    spent = 0
    count = 0
    failed = False
    for path in samples:
        if path.is_symlink():
            raise ValueError("unexpected snapshot symlink")
        sample = json.loads(path.read_text())
        key = snapshots.validate(sample)
        if path.name != key + ".json":
            raise ValueError("snapshot digest mismatch")
        for alias in aliases:
            if not re.fullmatch("[a-zA-Z0-9_-]+", alias):
                raise ValueError("invalid alias")
            target = out / (key + "-" + alias + ".result.json")
            if target.is_symlink():
                raise ValueError("unsafe result path")
            if target.exists():
                existing = json.loads(target.read_text())
                if (
                    existing.get("experiment") != experiment(cfg, alias)
                    or existing["case"] != key
                    or existing["provider"] != alias
                ):
                    raise ValueError(
                        "changed experiment: choose a new output directory"
                    )
                if existing["status"] != "ok":
                    failed = True
                continue
            if ceiling is not None and not cfg.get("prices", {}).get(alias):
                raise ValueError("price required for budgeted run")
            if count >= limit:
                return failed
            # Reserve each paid run before sending. An interrupted run needs explicit review.
            with target.open("x", encoding="utf-8") as file:
                row = evaluate(sample, alias, cfg)
                json.dump(row, file, ensure_ascii=False)
            count += 1
            failed |= row["status"] != "ok"
            print(key[:8], alias, row["status"])
            if ceiling is not None:
                if row["cost"] is None:
                    return True
                spent += row["cost"]
                if spent >= ceiling:
                    return failed
    return failed


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="action", required=True)
    hist = sub.add_parser("capture")
    hist.add_argument("--git", type=Path, required=True)
    hist.add_argument("--repository", required=True)
    hist.add_argument("--pr", type=int, required=True)
    hist.add_argument("--base", required=True)
    hist.add_argument("--head", required=True)
    hist.add_argument("--out", type=Path, required=True)
    run = sub.add_parser("run")
    run.add_argument("--live", action="store_true", required=True)
    run.add_argument("--config", type=Path, required=True)
    run.add_argument("--models", nargs="+", required=True)
    run.add_argument("--limit", type=int, default=3)
    run.add_argument("--input", type=Path, required=True)
    run.add_argument("--out", type=Path, required=True)
    show = sub.add_parser("report")
    show.add_argument("--input", type=Path, required=True)
    show.add_argument("--labels", type=Path)
    args = p.parse_args()
    if args.action == "capture":
        print(
            snapshots.save(
                args.out,
                historical(args.git, args.repository, args.pr, args.base, args.head),
            )
        )
    elif args.action == "run":
        if args.input.resolve() == args.out.resolve():
            p.error("separate input and output directories required")
        rules.verify(rules.DEST)
        paths = sorted(args.input.glob("*.json"))
        if not paths:
            p.error("no snapshots")
        if batch(
            paths,
            json.loads(args.config.read_text()),
            args.models,
            args.out,
            args.limit,
        ):
            raise SystemExit(1)
    else:
        rows = [
            json.loads(f.read_text()) for f in sorted(args.input.glob("*.result.json"))
        ]
        if not rows:
            p.error("no results")
        print(report(rows, json.loads(args.labels.read_text()) if args.labels else {}))


if __name__ == "__main__":
    main()
