"""Use the distributed example as the single source of defaults."""

import json
from pathlib import Path

TEMPLATE = json.loads(Path(__file__).with_name("config.example.json").read_text())


def options(config=None):
    result = {}
    for group in ("review", "interaction", "quality_gate", "local_verification"):
        defaults = TEMPLATE[group]
        overrides = (config or {}).get(group, {})
        if not isinstance(overrides, dict) or overrides.keys() - defaults.keys():
            raise ValueError("invalid configuration: " + group)
        for key, val in overrides.items():
            if type(val) is not type(defaults[key]) or type(val) is int and val < 1:
                raise ValueError(key)
        result.update(defaults)
        result.update(overrides)
        if "enabled" in defaults:
            result["local_enabled" if group == "local_verification" else "gate_enabled"] = result.pop(
                "enabled"
            )
    if result["allow_untrusted_execution"]:
        raise ValueError("V6 does not execute PR code")
    if not set(result["verify_severities"]) <= {"P0", "P1", "P2", "P3"}:
        raise ValueError("verify_severities")
    return result
