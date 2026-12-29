"""Opt-in: compare real Codex reviews of pinned local snapshots, without publication."""

import argparse
import copy
import hashlib
import json
from pathlib import Path
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import agent
import claim_evidence as ce
import review_memory
from options import options

# Fingerprint the whole input, including associated issues and file context.
PINS = {
    1110: "ed0a1c78cb6ad4985f70a141ca3391e03814065b3ac382ec7d3d79337a7f72f6",
    1302: "60079db4e8f975db15442674048727cbd2ec7654368f786ef8ca3e1a18a96698",
    1219: "070b69272d624f927c0741e593fa84b7a90cc3ed09825227e0982b29aa7c5d93",
    1242: "633412b1370f6831d81f907b2b9cfb109abcb51b7c8713bc8271f7500097fa1c",
    1244: "2b84c248cded768035466bd91428d7da7a35ce85a6caca5ddd23f69225e0f9a2",
}


REBUILT_PINS = {
    1110: "92cd022484e726c1c743e452c168b2e0e6e1e1819b93deceebe8a75c8f49b4e3",
    1302: "a183b5f211566d7946b58656b9441fe3cbff026f438b943f12a11ec75b441232",
}


# Fixed-snapshot acceptance checks only. No expected score is provided to Codex.
EXPECTED = {
    1110: {
        ("P2", "examples/README.md", 35),
        ("P3", "examples/features/core_layers.py", 31),
        ("P3", "examples/features/sparse_attention.py", 58),
    },
    1302: {("P2", "docs/zh/features/core_layers.md", 79)},
    1242: {("P3", "examples/cache/README_EN.md", 10)},
    1244: {("P3", "mindiesd/layers/flash_attn/vsa_tile_attention.py", 389)},
}


def check_findings(pr, record):
    locations = []
    for key in record.get("open", {}):
        severity = record.get("risks", {}).get(key, ["unknown"])[0]
        anchor = record.get("anchors", {}).get(key, ["", 0])
        locations.append((severity, *anchor[:2]))
    missing = EXPECTED.get(pr, set()).difference(locations)
    if any(level != "P3" for level, _, _ in missing):
        raise ValueError(f"Missing expected high-priority anchor: {sorted(missing)}")
    if missing:
        print("Manual comparison needed for P3 anchors", sorted(missing), flush=True)
    return sorted(item for item in locations if item[0] != "P3")


def replay(data, split):
    opts = options()
    body = data["snapshot"]["body"]
    original_cost, original_parts = ce.estimate, ce.parts
    forced = False

    def cost(s):
        nonlocal forced
        if split and not forced and s == body:
            forced = True
            return opts["session_input_limit"] + 1
        return original_cost(s)

    def parts(text, size):
        if split and text == body:
            size = min(size, 8000, max(200, len(body) // 2 + 1))
        return original_parts(text, size)

    m = review_memory.Memory(ROOT, {}, fresh=True, ephemeral=True, opts=opts)
    stats = dict(
        calls=0,
        max_model_calls=opts["max_model_calls"],
        token_budget=opts["token_budget"],
    )
    token = review_memory.current.set(m)
    meter = agent.usage.set(stats)
    try:
        with patch.object(ce, "estimate", cost), patch.object(ce, "parts", parts):
            text = agent.review(copy.deepcopy(data))
    finally:
        review_memory.current.reset(token)
        agent.usage.reset(meter)
    batches = stats.get("description_batches", [])
    print(data["pr"], "split" if split else "full", stats["calls"], batches, flush=True)
    print(text, flush=True)
    print("Assessment", m.audit.get("assessment"), flush=True)
    print("Findings", m.result.get("open", {}), flush=True)
    print(
        "Materials",
        [
            (row["number"], row["reason"], row["reviewed"])
            for row in stats.get("materials", [])
        ],
        flush=True,
    )
    print("Coverage", stats.get("module_only"), stats.get("unread_files"), flush=True)
    print("Usage", stats.get("input_tokens"), stats.get("output_tokens"), flush=True)
    primary = next(
        (r for r in stats.get("materials", []) if r["role"] == "primary"), {}
    )
    if split and not (
        forced
        and batches
        and batches[0]["complete"]
        and batches[0]["reviewed"] == len(body)
        and stats["stages"]["evidence_batch"]["calls"] >= 2
    ):
        raise ValueError("incomplete forced batch review")
    if not split and primary.get("reason") != "full":
        raise ValueError("full input required")
    if any(
        r["required"] and r["reason"] not in ("batched", "full")
        for r in stats.get("materials", [])
    ):
        raise ValueError("missing required evidence")
    if m.audit["points"] is None or stats.get("unread_files"):
        raise ValueError("unscored review or missing files")
    return (
        m.audit["points"],
        [r["value"] for r in m.audit["rows"]],
        text.splitlines()[-1],
        check_findings(data["pr"], m.result),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pr", type=int, choices=PINS)
    parser.add_argument(
        "--directory", type=Path, default=ROOT / ".regression-snapshots"
    )
    parser.add_argument(
        "--repeat",
        type=int,
        choices=range(1, 11),
        default=1,
        help="Number of independent full/split pairs. Uses real Codex quota.",
    )
    args = parser.parse_args()
    raw = (args.directory / f"{args.pr}.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() not in (
        PINS[args.pr],
        REBUILT_PINS.get(args.pr),
    ):
        raise ValueError("unrecognized snapshot")
    data = json.loads(raw)
    baseline = None
    drift = []
    for i in range(args.repeat):
        full, split = replay(data, False), replay(data, True)
        if baseline is None:
            baseline = full
        if full != baseline or split != baseline:
            drift.append((i + 1, full, split))
    if drift:
        raise SystemExit("Rating drift: " + str((baseline, drift)))


if __name__ == "__main__":
    main()
