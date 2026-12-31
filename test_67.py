import json
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import agent
import archive_review as ar
import options


class Archive(TestCase):
    def test_isolation(self):
        opts = options.options()
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "dry.sqlite"
            with ar.capture(db, "../1", opts):
                ar.start(dict(head="abc", _cache=object()), None)
                ar.finish("ok", {})
                with patch.object(agent, "_invoke", return_value={"result": 1}):
                    agent.invoke("prompt", None, "test")
            (f,) = ar.folder(db).glob("*.json")
            self.assertFalse(f.stat().st_mode & 0o077)
            rec = json.loads(f.read_text())
            self.assertNotIn("_cache", rec["data"])
            self.assertIsNone(ar.active.get())
            with patch.object(agent, "_invoke", side_effect=AssertionError):
                with self.assertRaises(ar.PlaybackMismatch):
                    self.replay(rec)

    def replay(self, rec):
        token = ar.active.set(dict(playback=iter(rec["calls"])))
        try:
            agent.invoke("wrong", None, "test")
        finally:
            ar.active.reset(token)

    def test_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for i in range(2):
                ar.save(root, dict(text="x" * 600000), dict(snapshot_days=1, snapshot_mb=1))
            self.assertEqual(len(list(root.glob("*.json"))), 1)


import subprocess

import evidence_tools as et


class Tools(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)

        def git(*args):
            return (
                subprocess.check_output(
                    [
                        "git",
                        "-C",
                        str(root),
                        "-c",
                        "user.name=A",
                        "-c",
                        "user.email=a@localhost",
                        "-c",
                        "core.hooksPath=/dev/null",
                        *args,
                    ]
                )
                .decode()
                .strip()
            )

        git("init", "-q")
        (root / "secret.py").write_text("hidden_marker")
        (root / "link.py").symlink_to("secret.py")

        def revision(value):
            (root / "route.py").write_text("def dispatch():\n    return " + value)
            git("add", ".")
            git("commit", "-qm", value)
            return git("rev-parse", "HEAD")

        base, head = revision("False"), revision("True")
        self.data = dict(head=head, snapshot=dict(base=base, merge_base=base), files=[])
        self.store = et.Store(root, self.data)

    def test_bound(self):
        rows = self.store.ask("compare_refs", path="route.py")
        self.assertEqual([r["text"].split()[-1] for r in rows], ["True", "False"])
        self.assertEqual(self.store.ask("find_definition", term="dispatch")[0]["path"], "route.py")
        self.assertEqual(self.store.ask("get_evidence", term=rows[0]["id"]), rows[:1])
        for path in ("../outside.py", "secret.py", "config.live.json", ".git/config", "/etc/passwd"):
            with self.assertRaises(ValueError):
                self.store.ask("read_file", path=path)
        self.assertFalse(self.store.ask("read_file", path="link.py"))
        self.assertFalse(self.store.ask("find_references", term="hidden_marker"))
        self.assertEqual(
            self.store.ask("read_lines", "merge_base", "route.py", start=2)[0]["text"],
            "    return False",
        )
        with self.assertRaises(ValueError):
            self.store.ask("read_file", "main", "route.py")
        with self.assertRaises(ValueError):
            self.store.ask("shell", term="id")

    def test_agent_selects_only_retrieved_rows(self):
        from unittest.mock import Mock

        from investigation import execute, publish

        q = dict(tool="compare_refs", side="head", path="route.py", term="", start=1, end=0)
        first = dict(status="search", questions=["routing"], reason="", evidence=[], requests=[q, q])
        done = dict(first, status="supported", evidence=["R0.0", "R0.1", "fake"])

        def trial(store):
            invoke = Mock(side_effect=[first, done])
            return execute(store, {}, invoke, None, {}, options.options())

        answer, rows = trial(self.store)
        self.assertEqual(answer["evidence"], ["R0.0", "R0.1"])
        self.assertEqual(len(self.store.history), 1)
        with patch("delta.git", side_effect=AssertionError):
            saved = et.RecordedStore(self.store.history, self.data)
            self.assertEqual(trial(saved), (answer, rows))
        p = {}
        publish(p, "G1", answer, rows, 1000)
        self.assertEqual(p["supplement"][0]["side"], "head")
        self.assertEqual(p["research"]["G1"]["sources"][0]["side"], "base")
        self.assertFalse(et.RecordedStore(self.store.history, dict(self.data, head="a" * 40)).ask(**q))

    def test_reserve(self):
        import investigation as inv

        opts = options.options()
        for info in [
            dict(calls=13),
            dict(input_tokens=310000),
            dict(stages={"investigate": {"input_tokens": 105000}}),
        ]:
            stats = dict(token_budget=350000, max_model_calls=16, calls=0)
            stats.update(info)
            self.assertFalse(inv.available(stats, opts, 1000, "before"))
        self.assertTrue(
            inv.available(
                dict(calls=5, token_budget=350000, max_model_calls=16, input_tokens=171000),
                opts,
                5000,
                "after",
            )
        )

    def test_followup_preserves_findings_and_requires_proof(self):
        from unittest.mock import Mock

        import planning
        from investigation import followup

        opts = options.options()
        original = dict(
            partial=True,
            gap="routing",
            findings=[dict(title="original")],
            ratings=[dict(value="unknown")],
        )
        for issue in ("missing", "dropped", "valid"):
            packet = dict(head=self.data["head"], files=[])
            req = dict(tool="read_lines", path="route.py", start=1, end=2, side="head", term="")
            first = dict(status="search", reason="check", questions=[], requests=[req], evidence=[])
            last = dict(first, status="supported", evidence=["R0.0"])
            check = dict(
                id="G1",
                path="route.py",
                status="resolved",
                claims=["enabled"],
                reason="ok",
                conclusion="ok",
                quote="def dispatch():" if issue != "missing" else "fake",
            )
            result = dict(
                original, gap_checks=[check], gap="", partial=False, ratings=[dict(value="3")]
            )
            if issue == "dropped":
                result["findings"] = []
            updated = followup(
                dict(_tools=self.store),
                packet,
                original,
                Mock(side_effect=[first, last, result]),
                None,
                dict(calls=0, token_budget=350000),
                opts,
            )
            self.assertEqual(updated["partial"], issue != "valid")
            if issue == "valid":
                self.assertIn("G1", planning.gap_review(packet, updated)[1])

    def test_no_wrong_side_proof(self):
        import investigation as inv

        base = self.data["snapshot"]["base"]
        src = dict(path="route.py", side="base", ref=base, id="R0.1", text="return False")
        group = dict(status="supported", require_base=True, sources=[src])
        p = dict(self.data, research={"G1": group})
        for ref, quote, ok in [
            (base, "return False", True),
            (base, "return True", False),
            (self.data["head"], "return False", False),
            (base, "", False),
        ]:
            src["ref"] = ref
            v = dict(
                id="G1", status="resolved", comparison=[dict(id="R0.1", quote=quote)] if quote else []
            )
            inv.validate_comparison(v, p)
            self.assertEqual(v["status"] == "resolved", ok)
        group.update(status="conflict", require_base=False)
        v = dict(id="G1", status="resolved")
        inv.validate_comparison(v, p)
        self.assertEqual(v["status"], "unknown")
        q = dict(gap_verdicts=dict(G1=v))
        inv.classify(p, {}, q)
        self.assertEqual(q["investigation_states"]["G1"], "EVIDENCE_CONFLICT")

    def test_preload_changed_guards_across_snapshots(self):
        from unittest.mock import Mock

        import investigation as inv

        head = ["def configure(data):", '    """' + ("long " * 1400) + '"""', "    return data"]
        base = head[:-1] + ["    if not data:", "        raise ValueError()", "    return data"]
        self.assertIn("    if not data:", et.changed_logic(head, base)[0][1])
        self.assertFalse(et.changed_logic(head, head))
        self.assertFalse(
            et.changed_logic(
                head, ["def configure(data):", '    """if old: return"""', "    return data"]
            )
        )
        answer = dict(status="missing", reason="need evidence", requests=[], evidence=[], questions=[])
        _, rows = inv.execute(
            self.store,
            dict(gap="lib.dispatch routing"),
            Mock(return_value=answer),
            None,
            None,
            options.options(),
        )
        self.assertEqual(rows[0]["path"], "route.py")
        self.assertEqual(rows[0]["side"], "head")

    def test_reference_window_ends_inside_unrelated_statement(self):
        import citations

        text = ")\nif enabled:\n    from .impl import load\nelse:\n    def load():\n        raise RuntimeError('missing')\nregistry = [\n"
        row = dict(path="api.py", text=text, side="head", start=55, ref=self.data["head"])
        index = citations.Index(dict(self.data, supplement=[row]))
        arg = dict(path="api.py", quote="raise RuntimeError('missing')", symbol="load")
        self.assertEqual(index.resolve(arg)["line"], 60)
        self.assertFalse(index.resolve(dict(arg, symbol="other"))["line"])

    def test_callee_in_partial_caller(self):
        import citations

        text = (
            "    )\n    params = build_input(\n        values=stage.values,\n    )\n    if next_step:\n"
        )
        row = dict(path="router.py", text=text, side="head", start=10, ref=self.data["head"])
        index = citations.Index(dict(self.data, supplement=[row]))
        arg = dict(path="router.py", quote="values=stage.values,", callee="build_input")
        self.assertEqual(index.resolve(arg)["line"], 12)
        self.assertFalse(index.resolve(dict(arg, callee="another"))["line"])
        short = citations.Index(
            dict(self.data, supplement=[dict(row, text=text.split("    )\n    if")[0])])
        )
        self.assertFalse(short.resolve(arg)["line"])

    def test_search_request_is_not_a_requirement(self):
        from unittest.mock import Mock

        import investigation as inv

        result = dict(
            status="search", questions=[], reason="", depends_on_base=True, requests=[], evidence=[]
        )
        for gap, expected in (("dispatch rules", False), ("目标分支 dispatch rules", True)):
            out, _ = inv.execute(
                self.store, dict(gap=gap), Mock(return_value=result), None, None, options.options()
            )
            self.assertEqual(out["require_base"], expected)

    def test_removed_parameter_uses_camel_case_reference(self):
        import review_context

        gap = "api.md no longer mentions the RouterGate option"
        files = [dict(path="docs/api.md", diff="-|router_gate|enabled|")]

        def read(path, ref):
            return "api.md option RouterGate\n" * 12 + "The router must use fast mode.\n"

        rows = list(review_context.document_lines(files, gap, self.data["head"], read, 2000))
        self.assertIn(13, [r["start"] for r in rows])

    def test_retry_preserves_requirements(self):
        import investigation

        prior = dict(sources=[dict(id="R1")], shared=["R2"], require_base=True, status="conflict")
        current = dict(sources=[dict(id="R3")], status="supported")
        investigation.merge_prior(current, prior)
        self.assertEqual(current["status"], "conflict")
        self.assertTrue(current["require_base"])
        self.assertEqual(current["shared"], ["R2"])
        self.assertEqual(len(current["sources"]), 2)

    def test_independent_gap_external_and_limit(self):
        import investigation as inv
        from unittest.mock import Mock

        for rounds in (2, 3):
            opts = options.options()
            stats = dict(
                calls=5,
                token_budget=350000,
                max_model_calls=16,
                investigations={"G1": dict(rounds=rounds)},
            )
            verdicts = {"G1": dict(status="unknown", evidence="Missing device trace")}
            packet = dict(self.data, research={"G1": dict(status="missing")})
            call = Mock(
                return_value=dict(status="external", questions=[], evidence=[], reason="unknown")
            )
            inv.revisit(
                dict(_tools=self.store),
                packet,
                {"G1": dict(gap="trace")},
                verdicts,
                call,
                None,
                stats,
                opts,
            )
            self.assertEqual(call.call_count, 3 - rounds)
            self.assertEqual(verdicts["G1"]["status"], "unknown")
            self.assertEqual(
                packet["research"]["G1"]["status"], "external" if rounds == 2 else "missing"
            )
        quality = dict(gap_verdicts=verdicts, investigation_states={"G1": "EXTERNAL_UNVERIFIED"})
        self.assertEqual(inv.explain(quality), ["Missing device trace"])
        verdicts["G1"]["evidence"] = "@someone"
        self.assertNotIn("@", inv.explain(quality)[0])

    def test_independent_gap_only_new_support(self):
        import investigation as inv
        from unittest.mock import Mock

        opts = options.options()
        for fresh in (True, False):
            stats = dict(calls=5, token_budget=350000, max_model_calls=16)
            src = dict(
                path="route.py", start=1, side="head", ref=self.data["head"], text="def dispatch():\n"
            )
            if not fresh:
                src["text"] += "    return True"
            packet = dict(self.data, supplement=[src])
            old = dict(
                path="route.py", line=1, code="def dispatch():", status="resolved", claims=["enabled"]
            )
            items = dict(G1=dict(gap="enabled", proposal=old))
            verdicts = dict(
                G1=dict(id="G1", status="unknown", evidence="need implementation", citations=[])
            )
            req = dict(tool="read_lines", side="head", path="route.py", start=1, end=2, term="")
            result = dict(status="search", evidence=[], requests=[req], reason="search", questions=[])
            proof = dict(
                id="G1",
                status="resolved",
                evidence="returns true",
                citations=[
                    dict(
                        path="route.py",
                        quote="return True",
                        before="def dispatch():",
                        role="required",
                        supports=[1],
                    )
                ],
            )
            call = Mock(side_effect=[result, dict(checks=[proof])])
            inv.revisit(dict(_tools=self.store), packet, items, verdicts, call, None, stats, opts)
            self.assertEqual(verdicts["G1"]["status"] == "resolved", fresh)

    def test_document_budget_preserves_rules_and_called_guard(self):
        import investigation

        unrelated = dict(path="helpers.py", symbol="other", start=1, text="pass")
        caller = dict(path="public.py", symbol="public", start=5, text="return delegate(x)")
        delegate = dict(path="impl.py", symbol="delegate", start=15, text="if not accepts(x):")
        guard = dict(path="checks.py", symbol="accepts", start=33, text="return x != 1")
        p = dict(
            head=self.data["head"],
            file_scope=dict(docs_only=True),
            files=[dict(path="usage.md", diff="@@ -0,0 +10 @@\n+public rejects fast_mode")],
            supplement=[unrelated, guard, delegate, caller],
        )
        investigation.prioritize(p, "public fast_mode")
        self.assertEqual(p["supplement"][0]["start"], 10)
        self.assertEqual(p["supplement"][-1], unrelated)
        self.assertEqual(p["supplement"][0]["scope"], "changed_text")

    def test_resolved_module_does_not_hide_new_question(self):
        import investigation
        from unittest.mock import Mock

        source = self.store.ask("named_bodies", path="route.py", term="dispatch")
        self.assertIn("return True", source[0]["text"])
        self.assertFalse(self.store.ask("named_bodies", path="route.py", term="dispatch_fake"))
        original = dict(
            id="G1",
            status="resolved",
            path="route.py",
            reason="initial",
            conclusion="ok",
            quote="def dispatch():",
            line=1,
            code="def dispatch():",
            claims=["dispatch"],
        )
        packet = dict(self.data, modules=[dict(gap_id="G1", gap="routing")])
        answer = dict(
            partial=True, gap="different question", gap_checks=[original], ratings=[], findings=[]
        )
        call = Mock(
            return_value=dict(answer, partial=False, gap="", gap_checks=[dict(original, id="G2")])
        )
        with patch.object(
            investigation, "execute", return_value=(dict(status="missing", reason=""), source)
        ):
            out = investigation.followup(
                dict(_tools=self.store), packet, answer, call, None, None, options.options()
            )
        self.assertEqual({r["id"] for r in out["gap_checks"]}, {"G1", "G2"})
        self.assertEqual(len(packet["modules"]), 2)
        self.assertFalse(out["partial"])

    def test_target_guard_and_real_caller(self):
        import investigation

        code = """from api import run_kernel
def impl(data_ranges):
    enabled = data_ranges is not None
    if enabled and width != height:
        raise ValueError("different shape")
    return run_kernel(data_ranges)
"""
        with patch.object(self.store, "read", return_value=code.splitlines()):
            packet = dict(supplement=[dict(path="kernel.py", text=code)])
            checks = investigation.target_guards(self.store, packet, "target data_ranges")
            self.assertEqual(len(checks), 2)
            self.assertEqual(checks[0]["ref"], self.data["snapshot"]["base"])
            self.assertIn("width != height", checks[1]["text"])
            self.assertFalse(investigation.target_guards(self.store, packet, "other_option"))
            self.assertFalse(self.store.ask("caller", path="kernel.py", term="data_ranges"))
            self.assertIn(
                "return run_kernel",
                self.store.ask("caller", path="kernel.py", term="run_kernel")[0]["text"],
            )

    def test_requested_call_survives_shared_budget(self):
        import investigation

        requested = dict(self.store.ask("read_lines", path="route.py")[0], requested=True)
        base = self.store.ask("read_lines", side="base", path="route.py")[0]
        p = {}
        investigation.publish(
            p, "G1", dict(status="missing", reason=""), [base, requested], len(requested["text"])
        )
        self.assertEqual(p["supplement"][0]["id"], requested["id"])
        self.assertFalse(p["research"]["G1"]["sources"])
