"""Opt-in live Codex preview. No platform access or durable session."""

import agent
import review_memory
from options import options
from test_automatic import snapshot


def main():
    files = {
        "calc.py": "def ratio(a, b):\n    return a / b",
        "caller.py": "from calc import ratio\nprint(ratio(1, 0))",
    }
    data = snapshot(files)
    data.update(head="a" * 40, command="review", repository="local:demo/calc")
    memory = review_memory.Memory(
        None, {}, ephemeral=True, opts=dict(options(), module_chars=70)
    )
    token = review_memory.current.set(memory)
    stats = {"calls": 0}
    meter = agent.usage.set(stats)
    try:
        agent.review(data)
        print(
            "modules",
            data["_quality"]["modules"],
            "coverage",
            data["_quality"]["coverage"],
            "usage",
            stats,
        )
        print("locations", [(x["path"], x["line"]) for x in memory.inline_plan])
        assert data["_quality"]["modules"] == 2
        assert any(x["path"] in files and x["line"] == 2 for x in memory.inline_plan)
    finally:
        agent.usage.reset(meter)
        review_memory.current.reset(token)


if __name__ == "__main__":
    main()
