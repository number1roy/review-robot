import json, os, re, logging, shutil, subprocess, tempfile, time
from pathlib import Path
import review_memory
from contextvars import ContextVar

isolated = ContextVar("isolated_cli", default=False)

ROOT = Path(__file__).resolve().parents[1]
BUNDLED = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"


def executable(path="auto"):
    cmd = shutil.which("codex") or BUNDLED if path == "auto" else path
    if not shutil.which(cmd):
        raise RuntimeError("找不到 Codex CLI，请配置绝对路径")
    return shutil.which(cmd)


def invoke(prompt, path, schema, stats, meter, start_call, timeout, rate_limited):
    env = {
        k: os.environ[k]
        for k in (
            "HOME",
            "PATH",
            "TMPDIR",
            "LANG",
            "CODEX_HOME",
            "OPENAI_API_KEY",
            "USER",
        )
        if k in os.environ
    }
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "answer.json"
        memory = (
            review_memory.current.get()
            if schema in ("schema.json", "incremental.json")
            else None
        )
        if isolated.get() or (memory and memory.ephemeral):
            memory = None
        sid = memory.sid if memory else ""
        while True:
            cmd = [
                executable(path),
                "exec",
                "--ignore-user-config",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "-c",
                "features.shell_tool=false",
            ]
            if sid:
                cmd.append("resume")
            cmd += ["--json"]
            if not memory:
                cmd.append("--ephemeral")
            cmd += ["--output-schema", str(ROOT / schema), "-o", str(out)]
            if sid:
                cmd.append(review_memory.thread_id(sid))
            cmd.append("-")
            start_call()
            started = time.monotonic()
            try:
                proc = subprocess.run(
                    cmd,
                    input=prompt,
                    text=True,
                    cwd=memory.directory if memory else tmp,
                    env=env,
                    capture_output=True,
                    timeout=timeout(),
                )
            finally:
                if stats is not None:
                    meter["elapsed_ms"] += round((time.monotonic() - started) * 1000)
            if not proc.returncode:
                break
            if re.search(r"\b429\b|rate.limit|usage limit", proc.stderr or "", re.I):
                raise rate_limited()
            error = (proc.stderr or "") + "\n" + (proc.stdout or "")
            if sid and re.search(
                r"(?:session|thread|rollout)[^\n]{0,100}(?:not found|does not exist|missing)|no (?:saved |matching )?(?:session|thread|rollout) (?:found|with|for)",
                error,
                re.I,
            ):
                logging.warning("Codex 会话缺失，使用上轮记录重建")
                sid = ""
                memory.rebuilt = True
                continue
            raise RuntimeError("Codex 执行失败，退出码 %d" % proc.returncode)
        if memory or stats is not None:
            ids = set()
            metered = False
            for line in (
                proc.stdout if isinstance(getattr(proc, "stdout", None), str) else ""
            ).splitlines():
                event = json.loads(line)
                if event.get("type") == "turn.completed" and stats is not None:
                    values = event.get("usage", {})
                    metered = {"input_tokens", "output_tokens"} <= values.keys()
                    for k, v in values.items():
                        if type(v) == int:
                            stats[k] = stats.get(k, 0) + v
                            meter[k] = meter.get(k, 0) + v
                if event.get("type") == "thread.started":
                    ids.add(review_memory.thread_id(event["thread_id"]))
            if stats is not None and not metered:
                stats["unknown_usage"] = True
        if memory:
            if len(ids) != 1:
                raise ValueError("Codex 未返回唯一会话 ID")
            actual = ids.pop()
            if sid and actual != sid:
                raise ValueError("Codex 恢复的会话与 PR 记录不一致")
            memory.sid = actual
        answer = json.loads(out.read_text())
        if schema in ("incremental.json", "module.json") or (
            schema == "schema.json" and "coverage" in answer
        ):
            required = json.loads((ROOT / schema).read_text())["properties"][
                "findings"
            ]["items"]["required"]
            if any(
                not isinstance(f, dict) or not set(required) <= f.keys()
                for f in answer["findings"]
            ):
                raise ValueError("missing V6 finding fields")
    return answer
