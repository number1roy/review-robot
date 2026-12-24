from unittest import TestCase
from options import options
from verification.engine import Engine
from verification.automatic import requests


def snapshot(files):
    return dict(
        files=[
            dict(
                path=p,
                diff=f"@@ -0,0 +1,{len(t.splitlines())} @@\n+"
                + "\n+".join(t.splitlines()),
            )
            for p, t in files.items()
        ],
        context=dict(head=files, changed=list(files)),
    )


class Automatic(TestCase):
    def test_eight_families(self):
        files = {
            "cli.py": 'def f(x): pass\nf()\nre.compile(r"[")\np.add_argument("--name")',
            "README.md": "[tool](cli.py) --name",
            "requirements.txt": "a>=3\na<2",
            ".pre-commit-config.yaml": "repos:\n- repo: local\n  hooks:\n  - id: check",
            "kernel.cpp": "int tile = 17 / 4;\nSyncAll();",
        }
        d = snapshot(files)
        e = Engine(d, dict(options(), max_verifications_per_review=60))
        e.preflight([dict(path="kernel.cpp", hunk=d["files"][-1]["diff"])])
        self.assertEqual(
            {r["validator"] for r in e.records},
            {
                "regex",
                "python",
                "documentation",
                "dependency",
                "precommit",
                "yaml",
                "reference",
                "operator",
            },
        )
        rows = {r["scope"]["operation"]: r["result"] for r in e.records}
        for k in ("arity", "compile", "bounds", "tail"):
            self.assertEqual(rows[k], "confirmed", k)
        self.assertEqual(rows["marker"], "inconclusive")
        self.assertEqual(rows["link"], "refuted")

    def test_scope(self):
        files = {"model.py": "tile = 17 / 4"}
        self.assertEqual(
            [r["validator"] for r in requests(files, snapshot(files)["files"], set())],
            ["python"],
        )

    def test_budget_missing(self):
        d = snapshot({"a.py": "pass", "b.py": "pass"})
        d["context"]["head"] = {}
        e = Engine(d, dict(options(), max_verifications_per_review=2))
        e.preflight()
        self.assertEqual(len(e.records), 1)
        self.assertFalse(e.records[0]["executed"])
