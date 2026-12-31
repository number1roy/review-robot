# Review Robot

The commands below install **v6.7.5**. See [configuration and evaluation](docs/v6.6.md) and [upgrade and rollback](docs/upgrade.md).

Version 6.7.5 searches pinned source, callers and tests when questions arise. Run `.venv/bin/python regression.py live --pr 1302 --repo 0` for an isolated review using current platform data and model quota. Only the production listener publishes. Recordings in `.review-archive/` include private code, prompts and responses. Protect them like the database. Set `review.record_reviews` to false to stop recording. The default retention is 14 days and 256 MiB per database, enforced on writes.

The host resolves verbatim quotes against the delivered revision, using fragment IDs, adjacent lines and Python ASTs. Independent verification tracks required evidence per claim. The optional `quality_gate.citation_repair` setting allows one bounded choice among ambiguous source matches. Existing sessions and databases need no migration.

Use `@alex-ai review fresh` to rerun a full review with 6.7.5. With independent verification enabled, `review.doc_gap_retry` (default `true`) allows one additional check of unresolved documentation gaps when new source evidence is available. It uses the same task budgets. Set it to `false` to disable that call. Markdown reviews prioritize linked guides, examples and implementation evidence requested by module reviews. Unresolved critical gaps still block scoring. With independent verification enabled and enough budget, Python registry and cross-file condition changes may trigger one extra model call to check callers, backend constraints and existing tests. No configuration change is required.

Version post6.5.16 adds resumable reviews for large verified dev merges targeting experimental in GitCode Ascend/MindIE-SD. A new `@alex-ai review` or `@alex-ai recheck` comment continues an unchanged snapshot. Replace alex-ai with your configured name. `review fresh` resets progress. Incomplete coverage blocks scoring and baseline updates.

A self-hosted PR reviewer for GitHub and GitCode. Mention a configured name in a PR conversation to request a Codex review. The platform displays the account that owns the token. The project is MIT licensed. Codex usage may incur charges.

Version post6.5.15 withholds scores for unresolved P2 verification, checks Python citation scope and preserves manual counterevidence across revisions. It accounts for routing cost on large PRs, checks historical evidence during rechecks and supports [explicit GitCode correction imports](docs/manual-revisions.md). It reports diff, critical evidence and full-file coverage separately. Complete structural excerpts can qualify for grade A. Missing required evidence still blocks scoring.

## Using 6.7.5

This version adjusts the source budget to the size of changed files, checks selected Python callers and allows up to two targeted evidence retries. Existing configuration limits still apply. Before upgrading, stop the old instance and back up the configuration, SQLite databases and session directories.

After the first successful scan, send `@alex-ai review fresh` to retry an incomplete review from scratch, including at the same commit. Use `@alex-ai recheck` to revisit earlier findings and `@alex-ai score` for the evidence breakdown. Replace `alex-ai` with your configured name. Send one command per new top-level PR comment.

Coverage grade B can mean that the reviewer used structured source excerpts even when all critical changes were covered. Grade C indicates an incomplete review or unresolved rating. Grade D means there was no readable diff. Coverage and the review score are separate.

## Quick start

Use macOS or Linux with Python 3.9+, venv, Git 2.25+ and a signed-in Codex CLI. The CLI must support structured output, ephemeral runs and session resume. Provide a token for the target platform with repository and PR read access. Publishing requires both conversation and inline comment permissions.

```bash
git clone --branch v6.7.5 --single-branch https://github.com/number1roy/review-robot.git
cd review-robot
python3 deploy.py --check
python3 deploy.py
```

The wizard installs pinned dependencies and review skills, checks connectivity and allows the token owner's user ID. Enter the token at the hidden prompt or supply GITHUB_TOKEN or GITCODE_TOKEN through the service environment. The wizard does not save the token. Keep configuration, databases and logs private. Reviews send selected PR content to Codex.

The default reviewer is imreview-v3 (Revision 3.1). Operator changes also use ascend-op-review. The installer fetches pinned rules from [agent-skills](https://github.com/number1roy/agent-skills) and verifies SHA-256 hashes on startup. No global skills are required. Set `REVIEW_ROBOT_SKILL=imreview-v2` when starting the service for compatibility.

After the first scan, add a new top-level PR comment containing only `@alex-ai help`. Substitute the name you configured. Try `review` for inline feedback and a score, `review fresh` for a clean session, `recheck` to revisit previous issues, `incremental` for recent changes, `summary` for an overview or `score` for the detailed rationale.

Preview runs locally. Stop it with Ctrl+C and run `python3 deploy.py --publish` to enable actual comments. Preview and live state are separate. Post a new command after the first live scan. Incomplete evidence can prevent a total score.

[Chinese manual](README.md) · [Upgrade and rollback](docs/upgrade.md) · [Development](CONTRIBUTING.md) · [Changes](CHANGELOG.md)
