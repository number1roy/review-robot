"""Minimized offline cases derived from MindIE-SD PRs, with no platform credentials."""

from regression_fixtures import module_reply, evidence
import json
import unittest
from unittest.mock import Mock, patch
import agent
import claim_evidence as ce
import context
import planning
from options import options
from test_v6 import result


def batches(chunks, replies, title=""):
    with patch.object(ce, "parts", return_value=iter(chunks)):
        return ce.summarize(
            "".join(chunks),
            title,
            Mock(side_effect=replies),
            "auto",
            None,
            100000,
            12000,
        )


class EvidenceCases(unittest.TestCase):
    def test_1242_short_unresolved_intro_is_transferred_verbatim(self):
        intro = "<!-- template -->\nFixes #669"
        answer = dict(status="unresolved", summary="缺少后续章节", quotes=[])
        notes, read = batches(
            [intro, "Purpose: AIDD"], [answer, evidence("Purpose: AIDD")]
        )
        self.assertEqual(read, len(intro + "Purpose: AIDD"))
        self.assertEqual(notes[0]["sources"], [dict(offset=0, text=intro)])
        self.assertNotIn("缺少后续章节", str(notes))
        for size, limit in [(2048, 128), (2049, 12000)]:
            notes, read = ce.summarize(
                "x" * size, "", Mock(return_value=answer), "auto", None, 100000, limit
            )
            self.assertEqual((notes, read), ([], 0))

    def test_1219_previous_quote_preserves_build_data(self):
        a = "# 14 passed in 0.46s"
        b = "BUILD_RC=0, MAX_JOBS=2, RSS=2911.4 MiB"
        notes, read = batches(
            [a, b], [evidence(a), evidence(a, "BUILD_RC=0", "MAX_JOBS=2", "2911.4 MiB")]
        )
        self.assertEqual(read, len(a + b))
        self.assertEqual(notes[1]["quote_origins"][0], dict(source="body", offset=0))
        self.assertEqual(notes[1]["quote_origins"][1]["offset"], len(a))

    def test_1242_title_is_not_body_evidence(self):
        title = "[Docs] English documentation update"
        body = "Fixes #669"
        notes, read = batches([body], [evidence(title, body)], title)
        self.assertEqual(read, len(body))
        self.assertEqual(notes[0]["quote_origins"][0]["source"], "title")
        notes, read = batches([body], [evidence(title), evidence(title)], title)
        self.assertEqual(read, 0)

    def test_1244_partial_failure_does_not_hide_later_negative_result(self):
        first = "pr_head=85acf00f77"
        missing = "raw samples 10 rounds"
        tail = "gate result FAIL"
        notes, read = batches(
            [first, missing, tail], [evidence(first), TimeoutError(), evidence(tail)]
        )
        self.assertEqual(read, len(first + tail))
        self.assertEqual(notes[-1]["offset"], len(first + missing))
        self.assertIn(tail, notes[-1]["quotes"])

    def test_1244_reextract_invalid_only(self):
        raw = "pr_head=85acf00f77\nround,ms\n0,21.22"
        notes, read = batches(
            [raw], [evidence("pr_head=85acf00f77", "invented"), evidence("0,21.22")]
        )
        self.assertEqual(read, len(raw))
        self.assertEqual(notes[0]["quotes"], ["pr_head=85acf00f77", "0,21.22"])

    def test_bad_quote_keeps_valid_evidence_without_credit_for_missing_data(self):
        raw = "actual 112 ms\n" + "x" * 40000
        notes, read = batches(
            [raw], [evidence("actual 112 ms", "imaginary"), TimeoutError()]
        )
        self.assertEqual(read, 0)
        self.assertEqual(notes[0]["quotes"], ["actual 112 ms"])
        self.assertTrue(notes[0]["incomplete"])


class DocumentationCases(unittest.TestCase):
    def case(self):
        # Exact diff sizes at e9ef198e01. No source or author records needed in CI.
        sizes = (
            3420,
            703,
            2877,
            1684,
            262,
            620,
            737,
            1381,
            2094,
            6480,
            2476,
            2488,
            3263,
            1162,
            2980,
            681,
            3156,
            1696,
            1565,
            10549,
            443,
            3450,
            1305,
            1612,
            1269,
            771,
            226,
            1143,
            3236,
            798,
            960,
        )
        self.assertEqual(sum(sizes), 65487)
        files = [
            dict(path=f"docs/en/{i}.md", diff="+" + "x" * (size - 1))
            for i, size in enumerate(sizes)
        ]
        return dict(
            command="review fresh",
            snapshot=dict(body="共修改 32 个文件"),
            files=files,
            skipped=0,
            context=dict(tree_audit=dict(status="verified", changed=31)),
        )

    def test_1242_global_scope_and_cross_module_gap(self):
        data = self.case()
        calls = []

        def invoke(prompt, path, schema):
            item = json.loads(prompt.splitlines()[-1])
            if schema == "module.json":
                scope = item["file_scope"]
                self.assertEqual(scope["total_loaded_files"], 31)
                self.assertEqual(len(scope["paths"]), 31)
                self.assertEqual(scope["batch_index"], len(calls) + 1)
                self.assertEqual(scope["batch_count"], 2)
                self.assertEqual(scope["current_batch_files"], len(item["files"]))
                self.assertEqual(scope["total_skipped_files"], 0)
                self.assertEqual(scope["paths"], [f["path"] for f in data["files"]])
                self.assertIn(planning.SCOPE_RULES, prompt)
                calls.append(len(item["files"]))
                return module_reply(
                    missing_diffs=["docs/en/30.md"] if len(calls) == 1 else [],
                    documentation_checks=["build"],
                )
            self.assertEqual(schema, "schema.json")
            self.assertIn(planning.SCOPE_RULES, prompt)
            pr = item["pr"]
            self.assertEqual(pr["file_scope"]["declared_files"], 32)
            self.assertEqual(pr["file_scope"]["total_changed_files"], 31)
            self.assertNotIn("gap_id", pr["modules"][0])
            self.assertIn("build", pr["modules"][0]["documentation_checks"])
            return result()

        with patch.object(agent, "invoke", invoke):
            self.assertIn("100/100", agent.review(data))
        self.assertEqual(calls, [27, 4])

    def test_unseen_dependency_is_blocking(self):
        d = self.case()

        def invoke(prompt, path, schema):
            if schema == "module.json":
                return module_reply(missing_diffs=["absent.md"])
            return result()

        with patch.object(agent, "invoke", invoke):
            self.assertIn("暂不评分", agent.review(d))

    def test_tree_mismatch_blocks_even_with_perfect_model_score(self):
        d = self.case()
        d["context"]["tree_audit"] = dict(
            status="mismatch", changed=32, missing=["missing.md"]
        )
        with patch.object(
            agent,
            "invoke",
            side_effect=[module_reply()] * 2 + [result()],
        ):
            self.assertIn("暂不评分", agent.review(d))


class PinnedTree(unittest.TestCase):
    base = "a" * 40
    head = "b" * 40

    def row(self, p, sha=None, mode="100644"):
        return dict(path=p, sha=sha or self.head, mode=mode, type="blob")

    def data(self, files):
        return dict(
            head=self.head,
            files=files,
            snapshot=dict(body="共修改 32 个文件", merge_base=self.base),
        )

    def test_1242_paged_diff_and_mode_changes(self):
        common = [self.row(f"f{i}") for i in range(100)]

        def api(url, **kw):
            sha = url.split("/")[-1]
            rows = (
                common
                if kw["page"] == 1
                else [
                    self.row("doc.md", sha),
                    self.row("tool", mode="100755" if sha == self.head else "100644"),
                ]
            )
            return dict(sha=sha, tree=rows)

        repo = Mock(github=False, api=Mock(side_effect=api))
        d = self.data([dict(path="doc.md", diff="+a"), dict(path="tool", diff="+b")])
        audit = context.audit_changes(repo, d, options())
        self.assertEqual(audit["status"], "verified")
        self.assertEqual(audit["changed"], 2)
        self.assertEqual(repo.api.call_count, 4)
        d["files"].pop()
        self.assertEqual(context.audit_changes(repo, d, options())["missing"], ["tool"])

    def test_rename_and_delete(self):
        repo = Mock(github=True)
        repo.api.side_effect = [
            dict(sha=self.base, tree=dict(sha="d" * 40)),
            dict(
                sha="d" * 40,
                truncated=False,
                tree=[self.row("old"), self.row("deleted")],
            ),
            dict(sha=self.head, tree=dict(sha="e" * 40)),
            dict(sha="e" * 40, truncated=False, tree=[self.row("new")]),
        ]
        files, _ = planning.select(
            [
                dict(
                    filename="new",
                    patch=dict(diff="+x", renamed_file=True, old_path="old"),
                ),
                dict(filename="deleted", patch="-x"),
            ],
            2,
            10,
            1,
        )
        audit = context.audit_changes(repo, self.data(files), options())
        self.assertEqual((audit["status"], audit["changed"]), ("verified", 2))

    def test_tree_failure_never_certifies_missing_files(self):
        d = self.data([dict(path="only", diff="+x")])
        for response in [
            dict(sha=self.base, tree=[], truncated=True),
            dict(sha=self.head, tree=[]),
            dict(sha=self.base, tree=[self.row(str(i)) for i in range(100)]),
            dict(sha=self.base, tree=[dict(path="x")]),
            None,
        ]:
            repo = Mock(github=False)
            repo.api.return_value = response
            audit = context.audit_changes(repo, d, options())
            self.assertEqual(audit["status"], "unavailable")
            self.assertLessEqual(repo.api.call_count, 2)
            self.assertEqual(
                planning.file_scope(dict(d, context=dict(tree_audit=audit)))["status"],
                "unconfirmed",
            )
        d["snapshot"].pop("merge_base")
        repo = Mock(github=False)
        self.assertEqual(
            context.audit_changes(repo, d, options())["status"], "unavailable"
        )
        repo.api.assert_not_called()

    def test_small_pr_does_not_pay_for_tree_diff(self):
        repo = Mock(github=True)
        d = self.data([dict(path="a", diff="+x")])
        d["snapshot"]["body"] = "Fixes #656"
        self.assertIsNone(context.audit_changes(repo, d, options()))
        repo.api.assert_not_called()

    def test_semantic_gap_is_not_cleared_by_file_presence(self):
        m = [
            dict(
                missing_diffs=["a"], gap="缺少接口约束", documentation_checks=["links"]
            )
        ]
        planning.reconcile_modules(m, dict(paths=["a"]))
        self.assertEqual(m[0]["gap_id"], "G1")
        self.assertEqual(m[0]["gap"], "缺少接口约束")


class ForcedReview(unittest.TestCase):
    """Exercise rendering and gating for identical whole and split descriptions."""

    def review_both(self, n, unresolved=False):
        case = json.loads((agent.ROOT / "historical_replays.json").read_text())[str(n)]
        chunks = [text.ljust(size) for size, text in case["fragments"]]
        body = "".join(chunks)
        files = [
            dict(path=f"docs/{i}.md", diff="+text")
            for i in range(31 if n == 1242 else 1)
        ]
        data = dict(
            pr=n,
            command="review fresh",
            snapshot=dict(title=case["title"], body=body, changed_files=len(files)),
            files=files,
            skipped=0,
        )
        rendered = []
        original = ce.estimate
        for forced in (False, True):
            prompts = []
            injected = []

            def estimate(text):
                if forced and not injected and text == body:
                    injected.append(True)
                    return 150000
                return original(text)

            def invoke(prompt, path, schema):
                item = json.loads(prompt.splitlines()[-1])
                if schema == "evidence_batch.json":
                    index = len(prompts)
                    prompts.append(item["text"])
                    if unresolved and index == 0:
                        return case["unresolved"]
                    return evidence(*case["responses"][index])
                if schema == "claim.json":
                    self.assertEqual(n, 1244)
                    self.assertIn("0,123", str(item))
                    return dict(status="bounded", reason=case["claim"])
                self.assertEqual(schema, "schema.json")
                meta = item["pr"]["snapshot"]
                self.assertFalse(meta.get("body_truncated"))
                if forced:
                    self.assertEqual(meta["reviewed_chars"], len(body))
                    notes = meta["evidence_batches"]
                    self.assertEqual(len(notes), len(chunks))
                    if n == 1219:
                        self.assertEqual(
                            notes[1]["quote_origins"][0], dict(source="body", offset=0)
                        )
                        self.assertIn("2911.4 MiB", notes[1]["quotes"])
                    if n == 1242:
                        if unresolved:
                            self.assertEqual(
                                notes[0]["sources"], [dict(offset=0, text=chunks[0])]
                            )
                        else:
                            self.assertEqual(
                                notes[0]["quote_origins"][0]["source"], "title"
                            )
                    if n == 1244:
                        raw = "".join(row["text"] for row in meta["csv_sources"])
                        self.assertEqual(raw.count("0,123"), 16)
                        self.assertIn("10 rounds ABBA", raw)
                else:
                    self.assertEqual(meta["body"], body)
                if n == 1244:
                    self.assertEqual(meta["round_tables"][0]["distinct_rounds"], 1)
                if n == 1242:
                    scope = item["pr"]["file_scope"]
                    self.assertEqual(
                        (scope["declared_files"], scope["total_loaded_files"]), (32, 31)
                    )
                a = result()
                for index, reason in [
                    (0, case.get("scope")),
                    (2, case["validation"]),
                    (3, case["claim"]),
                ]:
                    if reason:
                        a["ratings"][index].update(
                            value="2", evidence=reason, details=[reason]
                        )
                if n == 1242:
                    a["ratings"][3]["value"] = "NA"
                if n == 1244:
                    a["ratings"][3].update(
                        value="0", evidence="无任何证据", details=["无任何证据"]
                    )
                return a

            with (
                patch.object(agent, "invoke", invoke),
                patch.object(ce, "estimate", estimate),
                patch.object(ce, "parts", return_value=iter(chunks)),
            ):
                rendered.append(agent.review(data))
            self.assertEqual(prompts, chunks if forced else [])
        self.assertEqual(rendered[0], rendered[1])
        self.assertIn(str(case["score"]) + "/100", rendered[0])
        self.assertNotIn("无任何证据", rendered[0])
        for reason in (case.get("scope"), case["validation"], case["claim"]):
            if reason:
                self.assertIn(reason, rendered[0])

    def test_1219_cold_build(self):
        self.review_both(1219)

    def test_1242_docs_title(self):
        self.review_both(1242)

    def test_1242_unresolved(self):
        self.review_both(1242, unresolved=True)

    def test_1244_raw_rounds(self):
        self.review_both(1244)


class BudgetAndScope(unittest.TestCase):
    def test_invalid_quote_retry_never_spends_reserved_calls(self):
        stats = dict(calls=0, max_model_calls=3, token_budget=350000)

        def invoke(*args):
            stats["calls"] += 1
            return evidence("first", "invented")

        notes, read = ce.summarize(
            "first text", "", invoke, "auto", stats, 100000, 5000
        )
        self.assertEqual(stats["calls"], 1)
        self.assertEqual(read, 0)
        self.assertEqual(notes[0]["quotes"], ["first"])

    def test_ambiguous_cross_quote_is_not_misattributed(self):
        found, local, bad = ce.locate_quotes(
            ["same", "actual"], "", "same same actual", 10, "actual"
        )
        self.assertTrue(bad and local)
        self.assertEqual(found, {"actual": dict(source="body", offset=10)})

    def test_backoff_survives_quote_repair(self):
        with self.assertRaises(agent.RateLimited):
            batches(["first"], [evidence("invented"), agent.RateLimited()])

    def test_subset_does_not_claim_full_coverage(self):
        d = dict(
            snapshot=dict(changed_files=31, body="共修改 32 个文件"),
            files=[dict(path="one.md")],
        )
        self.assertEqual(planning.file_scope(d)["status"], "incomplete")
        self.assertEqual(planning.file_scope(dict(d, focused=True))["status"], "subset")
        self.assertEqual(
            planning.file_scope(dict(d, command="incremental"))["status"], "subset"
        )

    def test_explicit_platform_count_outweighs_prose(self):
        d = dict(
            snapshot=dict(changed_files="1", body="2 files changed"),
            files=[dict(path="one.md")],
        )
        self.assertEqual(planning.file_scope(d)["status"], "verified")
        self.assertEqual(planning.file_scope(d)["declared_files"], 2)
        self.assertEqual(
            planning.file_scope(dict(d, skipped=1))["status"], "incomplete"
        )

    def test_1242_declaration_alone_cannot_establish_completeness(self):
        d = dict(
            snapshot=dict(body="共修改 32 个文件"),
            files=[dict(path="one.md", diff="+a")],
        )
        with patch.object(agent, "invoke", return_value=result()):
            self.assertIn("暂不评分", agent.review(d))
