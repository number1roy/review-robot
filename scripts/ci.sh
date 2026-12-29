#!/bin/sh
# Install requirements-ci.txt for branch and statement coverage.
set -eu
cd "$(dirname "$0")/.."
unset GITHUB_TOKEN GITCODE_TOKEN OPENAI_API_KEY DEEPSEEK_API_KEY
python3 rules.py
python3 evaluate.py
if [ "${REQUIRE_COVERAGE:-0}" = 1 ] || python3 -c 'import coverage' 2>/dev/null; then
    python3 -m coverage run -m unittest discover -s . -p 'test_*.py' -q
    python3 -m coverage report
    python3 -m coverage json -o coverage.json
    python3 - <<'PY'
import json
with open("coverage.json") as stream:
    totals = json.load(stream)["totals"]
for name, key in (("Line", "statements"), ("Branch", "branches")):
    covered = totals["covered_lines" if key == "statements" else "covered_branches"]
    total = totals["num_" + key]
    print(f"{name} coverage: {covered}/{total} ({covered / total:.2%})")
PY
else
    echo 'Coverage skipped. Install requirements-ci.txt to enable it.'
    python3 -m unittest discover -s . -p 'test_*.py' -q
fi
python3 scripts/check_mutations.py
