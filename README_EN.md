# Review Robot

The commands below install the current main branch. See [configuration and evaluation](docs/v6.6.md).

A self-hosted PR reviewer for GitHub and GitCode. Mention a configured name in a PR conversation to request a Codex review. The platform displays the account that owns the token. The project is MIT licensed. Codex usage may incur charges.

## Quick start

Use macOS or Linux with Python 3.9+, venv, Git 2.25+ and a signed-in Codex CLI. The CLI must support structured output, ephemeral runs and session resume. Provide a token for the target platform with repository and PR read access. Publishing requires both conversation and inline comment permissions.

```bash
git clone --branch main https://github.com/number1roy/review-robot.git
cd review-robot
python3 deploy.py --check
python3 deploy.py
```

The wizard installs pinned dependencies and review skills, checks connectivity and allows the token owner's user ID. Enter the token at the hidden prompt or supply GITHUB_TOKEN or GITCODE_TOKEN through the service environment. The wizard does not save the token. Keep configuration, databases and logs private. Reviews send selected PR content to Codex.

The default reviewer is imreview-v3 (Revision 3.1). Operator changes also use ascend-op-review. The installer fetches pinned rules from [agent-skills](https://github.com/number1roy/agent-skills) and verifies SHA-256 hashes on startup. No global skills are required. Set `REVIEW_ROBOT_SKILL=imreview-v2` when starting the service for compatibility.

After the first scan, add a new top-level PR comment containing only `@alex-ai help`. Substitute the name you configured. Try `review` for inline feedback and a score, `review fresh` for a clean session, `recheck` to revisit previous issues, `incremental` for recent changes, `summary` for an overview or `score` for the detailed rationale.

Preview runs locally. Stop it with Ctrl+C and run `python3 deploy.py --publish` to enable actual comments. Preview and live state are separate. Post a new command after the first live scan. Incomplete evidence can prevent a total score.

[Chinese manual](README.md) · [Upgrade and rollback](docs/upgrade.md) · [Development](CONTRIBUTING.md) · [Changes](CHANGELOG.md)
