"""Small offline model responses shared by the regression tests."""


def module_reply(**overrides):
    return dict(
        {
            "findings": [],
            "contracts": "",
            "gap": "",
            "missing_diffs": [],
            "documentation_checks": [],
        },
        **overrides,
    )


def evidence(*quotes):
    return dict(status="evidence", summary="核实材料", quotes=list(quotes))


def assert_help(case, text, name):
    for cmd in ("score", "summary", "incremental", "recheck", "review"):
        case.assertIn("@" + name + " " + cmd, text)
