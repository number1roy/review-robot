"""Assert that selected historical defects fail their regression tests in a copy."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
SCOPE = (
    "test_pr_regressions.DocumentationCases.test_1242_global_scope_and_cross_module_gap"
)
LIMITS = "test_review_contracts.Limits."
CASES = [
    ("investigation.py", 'r["ref"] != packet.get("snapshot", {}).get(r["side"])', 'False',
     "test_67.Tools.test_no_wrong_side_proof"),
    ("investigation.py", 'used + cost > total * 30 // 100', 'False',
     "test_67.Tools.test_reserve"),
    ("investigation.py", 'any(updated.get(k) != answer.get(k) for k in ("findings", "followup", "claims"))', 'False',
     "test_67.Tools.test_followup_preserves_findings_and_requires_proof"),
    ("archive_review.py", 'or call["prompt"] != prompt', '',
     "test_67.Archive.test_isolation"),
    ("citations.py", "if ref and key != ref:", "if False:",
     "test_citations.Evidence.test_pinned_delivery"),
    ("citations.py", 'if len(hits) == 1 and row["line"] not in hits:', "if False:",
     "test_citations.Evidence.test_1302_parameter"),
    ("citations.py", "if covered != required:", "if False:",
     "test_citations.Claims.test_role_and_coverage"),
    ("citations.py", "if len(values) == 1 and type(values[0]) is int", "if values and type(values[0]) is int",
     "test_citations.Claims.test_repair"),
    ("quality_gate.py", 'if len(hits) == 1:', 'if False:',
     "test_doc_evidence.DocumentRetry.test_verbatim_block_shared_offset"),
    ("planning.py", 'if len(hits) == 1 and hits == nearby:', 'if False:',
     "test_doc_evidence.DocumentRetry.test_relocated_quote_requires_exact_independent_line"),
    ("quality_gate.py", 'and any(not planning.supplied_line(c, packet) for c in proof(check, fresh) if c.get("role","required") == "required")', 'and True',
     "test_doc_evidence.DocumentRetry.test_requires_new_proof"),
    ("review_context.py", 'stem in words and stem in used', 'stem in words',
     "test_doc_evidence.DocumentRetry.test_mode_requires_import_and_literal_and_document"),
    ("planning.py", 'matches.get(f["path"], 0)', '0',
     "test_doc_evidence.DocumentEvidence.test_final_packet_preserves_requested_diff_before_optional_prose"),
    ("quality_gate.py", 'if not item.get("require_citation"):', "if True:",
     "test_doc_evidence.DocumentEvidence.test_ambiguous_conclusion_needs_independent_source"),
    ("review_context.py", "if changed or (docs and RESOURCE.search(current)):", "if changed:",
     "test_doc_evidence.DocumentEvidence.test_same_content_guides_are_still_evidence"),
    ("review_context.py", "if len(part) <= limit:", "if True:",
     "test_doc_evidence.DocumentEvidence.test_no_incomplete_or_invalid_definition"),
    ("agent.py", 'remaining_tokens -= max(0, min(opts["token_budget"]//3, 105000) - stats.get("verify_reserve",0))', "remaining_tokens -= 0",
     "test_doc_evidence.DocumentEvidence.test_leave_budget_for_review_and_claim"),
    ("contract_review.py", "if c.lineno < min(hits) and imp in bindings:", "if False:",
     "test_contract_review.Contracts.test_registry_reaches_guard_and_prior_test"),
    ("contract_review.py", 'if arg.arg not in changed:', 'if True:',
     "test_contract_review.Contracts.test_new_mode_against_documented_consumer"),
    ("quality_gate.py", 'return bool(cited(a) & cited(b))', 'return True',
     "test_contract_review.Contracts.test_duplicate_requires_shared_proof_and_verdict"),
    ("sync_review.py", "if seen[p] == required[p]", "if True",
     "test_sync_review.Resume.test_resume_and_refresh"),
    ("sync_review.py", "if name in plan[\"imported\"]:", "if False:",
     "test_sync_review.Integration.test_prior_origins"),
    ("planning.py", 'not (include_p2 and f["severity"] == "P2")', 'True',
     "test_sync_review.Resume.test_p2_reaches_verification"),
    ("quality_gate.py", 'elif decisions[key] == "unverified" and f["severity"] == "P2":',
     'elif False:', "test_post6515.Verification.test_no_verdict"),
    ("quality_gate.py", 'prior_counterexample=manual["evidence"]', 'prior_counterexample=None',
     "test_post6515.Verification.test_manual_counterexample_survives"),
    ("source_budget.py", "if scope == owner]", "if True]",
     "test_post6515.History.test_same_text_different_function"),
    ("source_budget.py", "elif isinstance(node, ast.arg):", "elif False:",
     "test_post657.Evidence.test_shadowing"),
    ("context.py", 'if current and current == load(prior, meta["merge_base"]):', 'if current:',
     "test_post658.Large.test_verified_rename"),
    ("quality_gate.py", 'or chain == "cross_file" and len(paths) < 2', 'or False',
     "test_post659.Chain.test_upstream"),
    ("quality_gate.py", 'and False in states:', 'and states:',
     "test_post6510.History.test_original_compensation"),
    ("inline.py", 'r.get("path") == path and r.get("line") == line', 'r.get("line") == line',
     "test_post6511.Anchors.test_resume"),
    ("claim_evidence.py", 'if value == "0" and re.search(', 'if False and re.search(',
     "test_post6512.Allocation.test_1247_no_device_results"),
    ("revisions.py", 'require(stamp == token,', 'require(True,',
     "test_post6513.Manual.test_preview_replay_audit"),
    (
        "context.py",
        "if not fits():",
        "if False:",
        "test_post657.Evidence.test_serialized_limit",
    ),
    (
        "source_budget.py",
        'if len({r["start"] for r in rows}) != len(rows):',
        "if False:",
        "test_post657.Evidence.test_duplicate_is_not_complete",
    ),
    (
        "source_budget.py",
        "and not all(r in contracts or r in extra for r in group)",
        "and not any(r in contracts or r in extra for r in group)",
        "test_post657.Evidence.test_required_group_lost",
    ),
    (
        "context.py",
        'extension = min(hard_room, max(0, data.get("_supplement_room", 0) - left))',
        "extension = 0",
        "test_post657.Evidence.test_large_supplement_grows_only_to_cap",
    ),
    (
        "source_budget.py",
        'changed_full=len(whole & changed)',
        'changed_full=len(seen & changed)',
        "test_post657.Evidence.test_structural_grade_and_report",
    ),
    (
        "source_budget.py",
        "any(s in changed.get(m, ()) for m, _, s in hits)",
        "False",
        "test_post657.Evidence.test_required_test_cannot_fit",
    ),
    (
        "context.py",
        'extra = max(0, min(ceiling, demand + remaining) - budget["max_chars"])',
        "extra = 0",
        "test_post656.Coverage.test_single_large_source",
    ),
    (
        "source_budget.py",
        "names.setdefault(item.asname or item.name.split",
        "names.setdefault(item.name.split",
        "test_post656.Coverage.test_1314",
    ),
    (
        "source_budget.py",
        'choices.append((module(p) != "tests", -saved, p, parts))',
        'choices.append((False, -saved, p, parts))',
        "test_post656.Coverage.test_prefer_test_compression",
    ),
    (
        "agent.py",
        "for attempt in range(2):",
        "for attempt in range(1):",
        "test_post656.Coverage.test_supplement_twice",
    ),
    (
        "context.py",
        "start = supplied_windows[key]",
        "start = 0",
        "test_post656.Coverage.test_second_window_continues",
    ),
    (
        "agent.py",
        'if raw not in packet.get("supplement",[]) and labeled not in packet.get("supplement",[])',
        "if True",
        "test_post656.Coverage.test_no_duplicate_retry",
    ),
    (
        "adjudication.py",
        "if key in untouched:",
        "if False:",
        "test_post65.Followup.test_fresh_then_recheck",
    ),
    (
        "context.py",
        'elif opener == "](" or not',
        "elif True or not",
        "test_post65.Followup.test_1311",
    ),
    (
        "context.py",
        'side == "before" and change.get("created")',
        "False",
        "test_post65.Followup.test_known_absent_side",
    ),
    (
        "planning.py",
        "len(s) >= 4",
        "len(s) >= 3",
        "test_post65.Followup.test_mixed_dependencies",
    ),
    (
        "adjudication.py",
        'if (value == "3" and claims and packet.get("file_scope", {}).get("docs_only")',
        'if (False',
        "test_post65.Followup.test_deployment_claim_review",
    ),
    (
        "context.py",
        "if deferred and p not in critical and p not in history:",
        "if False:",
        "test_post65.Followup.test_deferred_before_optional",
    ),
    (
        "source_budget.py",
        'if not header or f.get("modified"):',
        "if not header:",
        "test_post65.Followup.test_modified_zero_context",
    ),
    (
        "planning.py",
        'if row.get("structured"):',
        "if False:",
        "test_post65.Followup.test_atomic_trim",
    ),
    (
        "context.py",
        "audit = audit_changes(repo, data, opts)",
        "audit = None",
        "test_review_contracts.GitCodeFlow.test_tree_connected",
    ),
    ("module.json", None, None, "test_review_contracts.ModuleContract.test_schema"),
    (
        "claim_evidence.py",
        "index >= 8",
        "index >= 99",
        LIMITS + "test_eight_chunk_limit",
    ),
    ("planning.py", "batch_count=len(batches)", "batch_count=1", SCOPE),
    ("agent.py", "prompt+=planning.SCOPE_RULES", 'prompt+=""', SCOPE),
    (
        "claim_evidence.py",
        'offset=offset + origin["offset"]',
        'offset=origin["offset"]',
        LIMITS + "test_repair_offset",
    ),
    (
        "claim_evidence.py",
        "pos = body.find(q)",
        "pos = -1",
        LIMITS + "test_unique_previous_quote",
    ),
    (
        "planning.py",
        "for source in (row, metadata)",
        "for source in (row,)",
        "test_review_contracts.Platform.test_nested_flags",
    ),
    (
        "claim_evidence.py",
        'item["csv_sources"] = raw',
        'item["csv_sources"] = []',
        "test_review_materials.EvidenceGuards.test_csv_rounds_match_full_and_batched",
    ),
    (
        "claim_evidence.py",
        "share = space - reserved",
        "share = space",
        "test_context_repair.Allocation.test_later_dependency_reserved",
    ),
    (
        "review_context.py",
        'target, base = meta.get("base"), meta.get("merge_base")',
        "target, base = None, None",
        "test_context_repair.EffectiveContext.test_target_change",
    ),
    (
        "planning.py",
        'for row in ctx.get("contracts", [])',
        "for row in []",
        "test_context_repair.EffectiveContext.test_module_received_contract",
    ),
    (
        "claim_evidence.py",
        'any(x.get("body_truncated") for x in required)',
        "False",
        "test_context_repair.Allocation.test_unread_not_scored",
    ),
    (
        "context.py",
        "and not TRIAL.search(clause)",
        "and True",
        "test_context_repair.References.test_trial_is_background",
    ),
    (
        "claim_evidence.py",
        "min(28000, budget // 3)",
        "0",
        "test_context_repair.Delivery.test_large_issue_beside_full_diff",
    ),
    (
        "context.py",
        "            if DIRECT.search(clause):",
        '            inherited = "background"\n            if DIRECT.search(clause):',
        "test_post5.Dependencies.test_unavailable_acceptance",
    ),
    (
        "twin.py",
        "if legacy:",
        "if False:",
        "test_post5.PendingDelivery.test_upgrade_retry",
    ),
    (
        "claim_evidence.py",
        "retained=raw,",
        "retained=(),",
        "test_post5.RawEvidence.test_dense_csv_once",
    ),
    (
        "review_context.py",
        "if not depth and not RESOURCE.search(current):",
        "if changed and not depth and not RESOURCE.search(current):",
        "test_post5.EffectiveSource.test_unchanged_forwarder",
    ),
    (
        "review_context.py",
        "if len(found) != 1 or found[0][0] not in tree.body:",
        "if len(found) != 1:",
        "test_post5.EffectiveSource.test_conditional_and_rebound",
    ),
    (
        "review_context.py",
        "return text[:end]",
        "return text[:limit]",
        "test_post5.EffectiveSource.test_complete_line_only",
    ),
    (
        "adjudication.py",
        'if levels & {"P0", "P1"}:',
        'if "P0" in levels:',
        "test_post6.Decisions.test_priority",
    ),
    (
        "adjudication.py",
        'if check.get("status") == "unknown":',
        "if False:",
        "test_post6.Decisions.test_1229_recheck",
    ),
    (
        "adjudication.py",
        "reasons <= seen",
        "reasons & seen",
        "test_post6.Decisions.test_mixed_reasons",
    ),
    (
        "adjudication.py",
        "return start if text.find(quote, start + 1) < 0 else -1",
        "return start",
        "test_post63.Decisions.test_overlap",
    ),
    (
        "adjudication.py",
        'old.get("snapshot") == stamp',
        "True",
        "test_post6.Evidence.test_drift",
    ),
    (
        "claim_evidence.py",
        "src = original or packet",
        "src = packet",
        "test_post6.Evidence.test_1302_blind_same_sources",
    ),
    (
        "claim_evidence.py",
        "if cost > min(limit, left):",
        "if False:",
        "test_post6.Evidence.test_budget",
    ),
    (
        "claim_evidence.py",
        "file_scope=scope,",
        "file_scope=dict(scope,status='not_checked'),",
        "test_post6.Evidence.test_verified_scope_1242",
    ),
    (
        "scripts/replay_pr.py",
        "if full != baseline or split != baseline:",
        "if full != split:",
        "test_post6.Evidence.test_repeat_detects_between_runs",
    ),
    (
        "adjudication.py",
        "order.insert(0, 3)",
        "order.append(3)",
        "test_post63.Decisions.test_zero",
    ),
    (
        "adjudication.py",
        'record.get("risks", {}).get(key) or previous.get("risks", {}).get(key)',
        'previous.get("risks", {}).get(key)',
        "test_post63.Decisions.test_upgrade",
    ),
    (
        "adjudication.py",
        'if value == "3" and unproven(audit):',
        "if False:",
        "test_post63.Decisions.test_invalid_source",
    ),
    (
        "context.py",
        "sha = tree_ref(repo, sha)",
        "sha = sha",
        "test_post63.Decisions.test_github_tree",
    ),
    (
        "agent.py",
        'packet["example_checks"]=checks',
        'packet["example_checks"]=[]',
        "test_post63.Decisions.test_example_pipeline",
    ),
    (
        "quality_gate.py",
        "elif index == 3 and distinct & used:",
        "elif False:",
        "test_post63.Decisions.test_shared_finding_forces_check",
    ),
    (
        "adjudication.py",
        "if offset < 0 or relation",
        "if relation",
        "test_post63.Decisions.test_historical_proof_link",
    ),
    (
        "planning.py",
        "if reference in constants:",
        "if False:",
        "test_post63.Decisions.test_constant_branch_hint",
    ),
    (
        "adjudication.py",
        'if relation in anchors and relation.startswith("V"):',
        "if False:",
        "test_post63.Decisions.test_proof_ids",
    ),
    (
        "adjudication.py",
        "pos = locate(provided.get(source), quote)",
        "pos = 0",
        "test_post63.Decisions.test_misbound_proof_ids",
    ),
    (
        "adjudication.py",
        'if anchor.get("version") != "historical"',
        "if True",
        "test_post64.Contracts.test_history",
    ),
    (
        "adjudication.py",
        'if value == "3" and "claims" in answer and not claims:',
        "if False:",
        "test_post64.Contracts.test_missing_claims",
    ),
    (
        "adjudication.py",
        "shared = refs & verified_refs",
        "shared = set()",
        "test_post64.Contracts.test_duplicate",
    ),
    (
        "adjudication.py",
        'if re.fullmatch(r"[CV]\\d+", quote.strip(), re.I):',
        "if quote == key and key in anchors:",
        "test_post64.Contracts.test_misbound",
    ),
    (
        "context.py",
        r"\bindependent merge\b",
        "independent",
        "test_post64.Contracts.test_dependency",
    ),
    (
        "adjudication.py",
        "and offset < pos + len(quote)",
        "and False",
        "test_post64.Contracts.test_overlapping_relation",
    ),
    (
        "context.py",
        "release = max(0, held - (16 if large_docs else 1))",
        "release = 0",
        "test_post65.Budget.test_reclaim_reads",
    ),
    (
        "context.py",
        "if deferred:",
        "if False:",
        "test_post65.Budget.test_last_read_and_last_character",
    ),
    (
        "context.py",
        "left -= remaining",
        "left -= remaining\n    remaining = 0",
        "test_post65.Budget.test_1289",
    ),
    (
        "source_budget.py",
        "not names.isdisjoint(_calls(n))",
        "False",
        "test_post65.Budget.test_structured",
    ),
    (
        "source_budget.py",
        'if all(r["parts"] == len(rows) for r in rows):',
        "if True:",
        "test_post65.Budget.test_structured",
    ),
    (
        "planning.py",
        'delivered.update(source_budget.supplied(body["context"]))',
        "delivered.update(paths)",
        "test_post65.Budget.test_module_visibility",
    ),
    (
        "agent.py",
        "source_budget.require_sources(answer,info)",
        "pass",
        "test_post65.Budget.test_critical",
    ),
    (
        "efficiency.py",
        "return used < budget and used + estimate <= budget",
        "return True",
        "test_v663.Budget.test_limits",
    ),
]


def change(original, before, after):
    if before is None:
        schema = json.loads(original)
        for field in ("missing_diffs", "documentation_checks"):
            schema["properties"].pop(field)
            schema["required"].remove(field)
        return json.dumps(schema)
    if original.count(before) != 1:
        raise ValueError(f"Mutation target changed: {before}")
    return original.replace(before, after)


def run(folder, *tests):
    return subprocess.run(
        [sys.executable, "-B", "-m", "unittest", "-q", *tests],
        cwd=folder,
        capture_output=True,
        text=True,
        timeout=90,
        env={**os.environ, "HOME": str(folder), "PYTHONDONTWRITEBYTECODE": "1"},
    )


def main():
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        for pattern in ("*.py", "*.json"):
            for path in ROOT.glob(pattern):
                if path.name == "config.example.json" or not path.name.startswith(
                    "config"
                ):
                    shutil.copyfile(path, folder / path.name)
        for name in ("verification", "skills", ".review-skills", "scripts"):
            if (ROOT / name).is_dir():
                shutil.copytree(
                    ROOT / name,
                    folder / name,
                    ignore=shutil.ignore_patterns("__pycache__", ".git"),
                )
        baseline = run(folder, *dict.fromkeys(case[3] for case in CASES))
        if baseline.returncode:
            raise SystemExit(baseline.stdout + baseline.stderr)
        for name, before, after, test in CASES:
            target = folder / name
            original = target.read_text()
            target.write_text(change(original, before, after))
            try:
                result = run(folder, test)
            finally:
                target.write_text(original)
            error = result.stderr
            method = test.split(".")[-1]
            if (
                result.returncode != 1
                or f"FAIL: {method} " not in error
                or "ERROR:" in error
                or "AssertionError" not in error
            ):
                raise SystemExit(
                    f"Undetected or invalid mutation {name} {before}: {test}\n{error[:1500]}"
                )
            print("Detected", name, before or "schema rollback")
        print(f"Mutation checks: {len(CASES)}/{len(CASES)} detected")


if __name__ == "__main__":
    main()
