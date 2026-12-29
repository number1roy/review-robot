"""Opt-in, local-only input capture. No model, platform or database access."""

import json
import os
from pathlib import Path
import re
import tempfile
from verification.evidence import digest

FIELDS = (
    "command",
    "repository",
    "pr",
    "head",
    "snapshot",
    "files",
    "skipped",
    "context",
    "recheck_scope",
    "focused",
)
HISTORY = (
    "round",
    "head",
    "base",
    "open",
    "archive",
    "checks",
    "anchors",
    "symbols",
    "signatures",
    "roots",
    "line_snapshot",
    "file_snapshot",
)
COMMANDS = ("review", "review fresh", "recheck")


def freeze(data, memory=None):
    packet = {k: data[k] for k in FIELDS if k in data}
    previous = memory.previous if memory else {}
    sample = dict(
        version=1,
        data=packet,
        previous={k: previous[k] for k in HISTORY if k in previous},
        sync=memory.sync if memory else {},
        last_round=memory.last_round if memory else 0,
    )
    # Detach the input before a reviewer can mutate it.
    return json.loads(json.dumps(sample, ensure_ascii=False))


def validate(sample):
    data = sample["data"]
    if (
        sample["version"] != 1
        or data["command"] not in COMMANDS
        or set(data) - set(FIELDS)
        or not re.fullmatch(r"(gitcode|github):[\w.-]+/[\w.-]+", data["repository"])
        or type(data["pr"]) is not int
        or data["pr"] < 1
        or not data["head"]
        or not data["files"]
        or not all(x["path"] and x["diff"] for x in data["files"])
        or set(sample["previous"]) - set(HISTORY)
    ):
        raise ValueError("invalid shadow snapshot")
    return digest(sample)


def save(directory, sample):
    key = validate(sample)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ValueError("unexpected shadow symlink")
    target = directory / (key + ".json")
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, encoding="utf-8") as out:
        json.dump(sample, out, ensure_ascii=False)
        out.flush()
        try:
            os.link(out.name, target)
        except FileExistsError:
            if target.is_symlink() or json.loads(target.read_text()) != sample:
                raise ValueError("snapshot collision")
    return target


class Capture:
    def __init__(self, path, config):
        cfg = config.get("shadow_capture", {})
        self.directory = Path(str(path) + ".shadow")
        self.rate = cfg.get("percent", 0)
        self.allowed = cfg.get("repositories", [])
        if (
            cfg.keys() - {"percent", "repositories"}
            or type(self.rate) is not int
            or not 0 <= self.rate <= 100
            or not isinstance(self.allowed, list)
            or (self.rate and not self.allowed)
            or not all(
                isinstance(x, str)
                and re.fullmatch(r"(gitcode|github):[\w.-]+/[\w.-]+", x)
                for x in self.allowed
            )
        ):
            raise ValueError("invalid shadow_capture")

    def selected(self, data):
        return (
            self.rate
            and data["repository"] in self.allowed
            and data["command"] in COMMANDS
            and int(digest([data["repository"], data["pr"]])[:8], 16) % 100 < self.rate
        )
