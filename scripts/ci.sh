#!/bin/sh
# Run inside an isolated Python environment with requirements.txt installed.
set -eu
cd "$(dirname "$0")/.."
unset GITHUB_TOKEN GITCODE_TOKEN OPENAI_API_KEY DEEPSEEK_API_KEY
python3 rules.py
python3 evaluate.py
python3 -m unittest discover -s . -p 'test_*.py' -q
