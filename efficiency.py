"""Process-local immutable evidence cache and conservative recheck scope."""

from collections import OrderedDict
from threading import Lock
from verification.evidence import digest


class RateLimited(RuntimeError):
    pass


class BudgetExceeded(RuntimeError):
    pass


def allocate(stats, chars, issues):
    """Partition the soft budget before optional work. Never raise the call cap."""
    total = stats["token_budget"]
    stats["verify_reserve"] = min(total // 3, 16000 + chars // 2 + 3000 * issues)
    stats["main_estimate"] = min(total // 2, 20000 + chars // 2 + 1500 * issues)


def available(stats, reserve=0, stage="", estimate=0):
    if not stats:
        return True
    if stats["calls"] + reserve >= stats.get("max_model_calls", 10):
        return False
    budget = stats.get("token_budget", 350000)
    reserved = stats.get("verify_reserve", 0)
    used = stats.get("input_tokens", 0) + stats.get("output_tokens", 0)
    if stage == "verify" and reserved:
        # A single main invocation can overshoot. Charge verification separately.
        meter = stats.get("stages", {}).get("verify", {})
        verified = meter.get("input_tokens", 0) + meter.get("output_tokens", 0)
        return verified < reserved or used < budget
    if stage in ("review", "incremental"):
        return used < budget
    return used + estimate < budget - reserved


class Cache:
    def __init__(self, capacity=128):
        self.capacity = capacity
        self.entries = OrderedDict()
        self.lock = Lock()

    def get(self, key, load, stats=None):
        with self.lock:
            if key in self.entries:
                self.entries.move_to_end(key)
                if stats is not None:
                    stats["cache_hits"] = stats.get("cache_hits", 0) + 1
                return self.entries[key]
        value = load()
        with self.lock:
            self.entries[key] = value
            if len(self.entries) > self.capacity:
                self.entries.popitem(last=False)
        return value


def hashes(files):
    return {f["path"]: digest(f["diff"]) for f in files}


def focus(previous, files, contract):
    """Compare complete PR manifests, never infer a deleted or unlocated old finding."""
    prior = previous.get("diff_hashes", {})
    if not previous.get("open") or not prior or previous.get("contract") != contract:
        return []
    current = hashes(files)
    if len(current) != len(files) or not prior.keys() <= current.keys():
        return []
    paths = {p for p, h in current.items() if prior.get(p) != h}
    for ident, issue in previous["open"].items():
        loc = previous.get("anchors", {}).get(ident)
        if not loc or loc[0] not in current or "P0" in issue or "P1" in issue:
            return []
        paths.add(loc[0])
    return [f for f in files if f["path"] in paths] if len(paths) < len(files) else []
