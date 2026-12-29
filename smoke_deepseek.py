"""Explicitly opt in to six synthetic Responses API probes. Never reads a PR or DB."""

import argparse
import json
import sys
from providers import deepseek


def probe(model):
    cfg = dict(model=model, credential_ref="DEEPSEEK_API_KEY", max_output_tokens=4096)
    prompts = {
        "summary": "Summarize a README typo fix: change 'teh' to 'the'.",
        "route": "Classify README typo fix. No operators, no uncertainty or topics.",
        "module": "Review a README typo fix. No findings, contracts or gaps.",
        "schema": "Review a README typo fix. No findings, gaps or followup. "
        "Full coverage. Exactly five rating objects for scope, correctness, testing, claims, simplicity. Each value is the string '3', evidence a short string, details and refs empty arrays.",
        "incremental": "Review a README typo fix. No issues or gaps.",
        "verify": "Verify R1-1. total must multiply price and count. "
        "Previously price.py:3 returned price + count. Now it returns price * count. "
        "Return one check with evidence. No local validation or new cause: "
        "local_relation none, consequence unknown, cause_line 0, "
        "reachability, cause_path and cause_code empty strings.",
    }
    for name, prompt in prompts.items():
        result, usage = deepseek.invoke(cfg, prompt, name + ".json", lambda: 120)
        if name == "verify" and [(c["id"], c["status"]) for c in result["checks"]] != [
            ("R1-1", "fixed")
        ]:
            raise ValueError("incorrect verification")
        print(name, "ok", json.dumps(usage, sort_keys=True))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--model",
        choices=["deepseek-flash", "deepseek-v4-pro"],
        default="deepseek-flash",
    )
    p.add_argument(
        "--live", action="store_true", help="send synthetic requests, charges may apply"
    )
    args = p.parse_args()
    if not args.live:
        p.error("no requests sent; --live is required")
    try:
        probe(args.model)
    except (ValueError, OSError, RuntimeError) as exc:
        sys.exit("probe failed: " + type(exc).__name__)
