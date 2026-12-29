"""Immutable task-local stage selection. No implicit cross-provider fallback."""

from contextvars import ContextVar
from copy import deepcopy
from threading import BoundedSemaphore
import re
from verification.evidence import digest
from . import deepseek

current = ContextVar("agent_plan", default=None)
STAGES = {
    "route",
    "module",
    "summary",
    "review",
    "recheck",
    "incremental",
    "score",
    "verify",
}
LOCAL = {"type": "codex_cli"}


class Router:
    def __init__(self, config):
        cfg = config.get("agent", {"default": "local", "providers": {"local": LOCAL}})
        if (
            not isinstance(cfg, dict)
            or cfg.keys()
            - {
                "default",
                "providers",
                "routing",
                "fallback",
                "shadow",
                "allow_remote_publish",
            }
            or cfg.get("fallback", "disabled") != "disabled"
            or cfg.get("shadow", False) is not False
        ):
            raise ValueError("unsupported agent settings")
        self.allow_remote_publish = cfg.get("allow_remote_publish", False)
        if type(self.allow_remote_publish) is not bool:
            raise ValueError("allow_remote_publish")
        providers = deepcopy(cfg.get("providers"))
        routes = cfg.get("routing", {})
        if (
            not isinstance(providers, dict)
            or not isinstance(routes, dict)
            or routes.keys() - STAGES
            or cfg.get("default") not in providers
        ):
            raise ValueError("invalid agent routes")
        self.routes = {}
        self.semaphores = {}
        self.cli = None
        for stage in sorted(STAGES):
            name = routes.get(stage, cfg["default"])
            if not isinstance(name, str):
                raise ValueError("invalid provider alias")
            item = providers.get(name)
            if not isinstance(item, dict) or not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
                raise ValueError("invalid provider")
            item = dict(item)
            if item.get("type") == "codex_cli":
                if item.keys() - {"type", "executable", "account"}:
                    raise ValueError("invalid Codex settings")
                item["executable"] = item.get("executable", config.get("codex", "auto"))
                if not isinstance(item["executable"], str) or not item["executable"]:
                    raise ValueError("invalid executable")
                if self.cli and self.cli != item["executable"]:
                    raise ValueError("only one Codex executable supported")
                self.cli = item["executable"]
            elif item.get("type") == "deepseek_responses":
                if item.keys() - {
                    "type",
                    "model",
                    "credential_ref",
                    "allowed_repositories",
                    "max_concurrency",
                    "max_output_tokens",
                    "account",
                }:
                    raise ValueError("invalid DeepSeek settings")
                allowed = item.get("allowed_repositories")
                if (
                    item.get("model") not in ("deepseek-flash", "deepseek-v4-pro")
                    or not re.fullmatch(
                        r"DEEPSEEK_[A-Z0-9_]*KEY", item.get("credential_ref", "")
                    )
                    or not isinstance(allowed, list)
                    or not allowed
                    or not all(
                        isinstance(r, str)
                        and re.fullmatch(r"(github|gitcode):[\w.-]+/[\w.-]+", r)
                        for r in allowed
                    )
                ):
                    raise ValueError(
                        "invalid DeepSeek model, key reference or allowlist"
                    )
                for field in ("max_concurrency", "max_output_tokens"):
                    if type(item.get(field, 1)) is not int or item.get(field, 1) < 1:
                        raise ValueError(field)
                self.semaphores.setdefault(
                    name, BoundedSemaphore(item.get("max_concurrency", 2))
                )
            else:
                raise ValueError("unknown provider")
            self.routes[stage] = (name, item)
        self.fingerprint = digest(self.routes)

    def check_publish(self, publish):
        if publish and self.semaphores and not self.allow_remote_publish:
            raise ValueError(
                "DeepSeek 仅限预览，正式模式需显式启用 agent.allow_remote_publish"
            )

    def check(self, repositories):
        seen = set()
        for name, item in self.routes.values():
            if name in seen or item["type"] == "codex_cli":
                continue
            seen.add(name)
            for r in repositories:
                self.authorize(item, r["platform"] + ":" + r["repo"])
            deepseek.credential(item["credential_ref"])

    @staticmethod
    def authorize(item, repo):
        if (
            item["type"] == "deepseek_responses"
            and repo not in item["allowed_repositories"]
        ):
            raise deepseek.PermanentError("repository not authorized for DeepSeek")

    def select(self, repo, command, stage="review"):
        if stage in ("review", "incremental", "supplement"):
            stage = "review" if command == "review fresh" else command
        name, item = self.routes[stage]
        self.authorize(item, repo)
        return name, item, digest(item)

    def run(self, data, callback):
        token = current.set((self, data["repository"], data["command"]))
        try:
            return callback(data)
        finally:
            current.reset(token)
