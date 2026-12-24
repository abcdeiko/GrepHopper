import tempfile
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

from grephopper import api, provenance, revision_index, search, workspace
from tests.test_tracking_git import git


class ContextOptions(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.roots = [str(base / name) for name in ("alpha", "beta")]
        self.source = (
            "def charge_item(): return 10\n"
            "def charge_retry(): return 20\n"
            "def charge_balance(): return 30\n"
            "def long_invoice(): return '"
            + "Ю" * 250
            + " paymentMarker "
            + "Ж" * 400
            + "'\n"
        )
        for root in self.roots:
            Path(root).mkdir()
            (Path(root) / "billing.py").write_text(self.source)
        self.db = workspace.connect(base / "index.sqlite")
        self.addCleanup(self.db.close)
        workspace.refresh(self.db, self.roots, "native")
        self.enterContext(
            patch.object(search, "configured_embeddings", return_value=None)
        )
        self.enterContext(
            patch.dict(
                "os.environ", GREPHOPPER_TRANSLATE_DIR="", GREPHOPPER_RERANK_DIR=""
            )
        )

    def test_adaptive_is_optional_and_respects_explicit_limits(self):
        for query, expected in (
            ("charge_item", 3000),
            ("GET /v2/billing", 3000),
            ("Как работает Invoice::charge_item?", 3000),
            ("Что вернёт peek при пустой очереди?", 3000),
            ("When does chargeItem retry?", 3000),
            ("How does the app retry failed payments?", 4500),
            ("Как проходит повторная оплата?", 4500),
        ):
            with self.subTest(query=query):
                result = search.context(self.db, query, adaptive=True)
                self.assertEqual(result["budget"], expected)
                self.assertEqual(result, search.context(self.db, query, expected))
        query = "Почему повторяется оплата?"
        self.assertEqual(search.context(self.db, query)["budget"], 3000)
        self.assertEqual(
            search.context(self.db, query, 256, adaptive=True, compact=True)["budget"],
            256,
        )
        with self.assertRaisesRegex(ValueError, "budget"):
            search.context(self.db, query, 0, adaptive=True)

    def test_compact_round_trip_keeps_diagnostics_and_identical_files_in_each_root(
        self,
    ):
        options = dict(
            intent="compare",
            diagnostics=True,
            repos=self.roots,
            _provenance=partial(provenance.lookup, self.db),
        )
        plain = search.context(self.db, "charge", **options)
        packed = search.context(self.db, "charge", compact=True, **options)
        self.assertNotIn("files", plain)
        self.assertEqual([f["repo"] for f in packed["files"]], self.roots)
        self.assertLess(packed["estimated_tokens"], plain["estimated_tokens"])
        self.assertLessEqual(search._tokens(packed), packed["estimated_tokens"])
        files = packed.pop("files")
        for row in packed["evidence"]:
            self.assertTrue(
                row.keys().isdisjoint(("repo", "path", "digest", "provenance"))
            )
            row.update(files[row.pop("file")])
        packed.pop("estimated_tokens")
        plain.pop("estimated_tokens")
        self.assertEqual(packed, plain)

    def test_freed_space_is_used_for_another_citation(self):
        options = dict(
            repo=self.roots[0],
            diagnostics=True,
            _provenance=partial(provenance.lookup, self.db),
        )
        complete = search.context(self.db, "charge_item", compact=True, **options)
        budget = complete["estimated_tokens"]
        packed = search.context(self.db, "charge_item", budget, compact=True, **options)
        plain = search.context(self.db, "charge_item", budget, **options)
        self.assertEqual(packed["evidence"], complete["evidence"])
        self.assertGreater(len(packed["evidence"]), len(plain["evidence"]))
        self.assertEqual([e["file"] for e in packed["evidence"]], [0, 0, 0])
        self.assertLessEqual(search._tokens(packed), packed["estimated_tokens"])
        self.assertLessEqual(packed["estimated_tokens"], budget)

    def test_assessment_ignores_an_example_with_both_quotes_outside_the_window(self):
        code = (
            'def body(delay):\n    """\n    text only\n'
            + "    if delay < 0: return -7\n" * 60
            + '    """\n    return delay\n'
        )
        Path(self.roots[0], "example.py").write_text(code)
        workspace.refresh(self.db, self.roots, "native")
        result = search.context(
            self.db,
            "body delay >= 0",
            repo=self.roots[0],
            path_glob="example.py",
            budget=420,
            compact=True,
            assess=True,
        )
        shown = result["evidence"][0]["text"]
        self.assertIn("if delay < 0", shown)
        self.assertNotIn('"""', shown)
        self.assertEqual(result["assessment"]["status"], "missing_condition")

    def test_early_return_of_another_value_is_not_counterevidence(self):
        Path(self.roots[0], "plan.py").write_text(
            "def plan(total, cost):\n"
            "    if total < cost:\n"
            "        return 'wait'\n"
            "    return 'go'\n"
        )
        workspace.refresh(self.db, self.roots, "native")
        for compact in (True, False):
            for value, expected in (
                ("go", "unverified"),
                ("wait", "possible_counterevidence"),
            ):
                ctx = api.invoke(
                    self.db,
                    "get_context",
                    dict(
                        query=f"Does plan return '{value}' when total >= cost?",
                        repo=self.roots[0],
                        path_glob="plan.py",
                        assess=True,
                        compact=compact,
                    ),
                )
                self.assertIn("return 'go'", ctx["evidence"][0]["text"])
                self.assertEqual(ctx["assessment"]["status"], expected)

    def test_compact_unicode_columns_without_provenance(self):
        result = search.context(
            self.db, "paymentMarker", 256, repo=self.roots[0], compact=True
        )
        self.assertNotIn("provenance", result["files"][0])
        row = result["evidence"][0]
        self.assertEqual(row["file"], 0)
        line = self.source.splitlines()[row["start"] - 1]
        self.assertGreater(row["column_start"], 1)
        self.assertEqual(row["text"], line[row["column_start"] - 1 : row["column_end"]])
        self.assertIn("paymentMarker", row["text"])
        self.assertLessEqual(search._tokens(result), result["estimated_tokens"])
        self.assertLessEqual(result["estimated_tokens"], 256)

    def test_empty_and_tiny_compact_results(self):
        empty = search.context(self.db, "zzzyyyxxx", compact=True)
        self.assertEqual(empty["files"], [])
        self.assertEqual(empty["evidence"], [])
        minimum = search.context(self.db, "charge", 20, compact=True)
        self.assertEqual(set(minimum), {"estimated_tokens"})
        self.assertLessEqual(search._tokens(minimum), minimum["estimated_tokens"])
        self.assertLessEqual(minimum["estimated_tokens"], 20)
        with self.assertRaisesRegex(ValueError, "too small"):
            search.context(self.db, "charge", 1, compact=True)

    def test_compact_revision_includes_metadata_in_budget(self):
        root = self.roots[0]
        git(root, "init", "-qb", "main")
        git(root, "add", ".")
        git(root, "commit", "-qm", "base")
        cache = self.enterContext(revision_index.Cache())
        with cache.snapshot(root, "HEAD") as (db, sha):
            envelope = dict(repo=root, revision="HEAD", sha=sha)
            opts = dict(diagnostics=True, compact=True, _envelope=envelope)
            for budget in (256, 3000):
                result = search.context(db, "charge_item", budget, **opts)
                response = dict(envelope, result=result)
                self.assertLessEqual(
                    search._tokens(response), result["estimated_tokens"]
                )
                self.assertLessEqual(result["estimated_tokens"], budget)
                self.assertEqual(result["files"][0]["repo"], root)
                self.assertEqual(
                    result["evidence"][0]["text"], self.source.splitlines()[0]
                )
            self.assertIn("diagnostics", result)
            with self.assertRaisesRegex(ValueError, "budget.*revision"):
                search.context(db, "charge_item", 20, **opts)

    def test_pair_uses_a_visible_guard_and_preserves_citation_metadata(self):
        body = (
            "def submit(x):\n    a = left(x)\n    return right(a)\n\n"
            "def left(x):\n    if x == 41:\n        return 'first'\n    return x\n\n"
            "def right(x):\n    if x == 42:\n        return 'second'\n    return x\n"
        )
        root = self.roots[0]
        (Path(root) / "rates.py").write_text(body)
        workspace.refresh(self.db, self.roots, "native")
        for query in (
            "What does submit() return when x == 42?",
            "Что вернёт submit при 42?",
        ):
            opts = dict(
                query=query,
                repo=root,
                path_glob="rates.py",
                compact=True,
                diagnostics=True,
                assess=True,
                adaptive=True,
            )
            full = api.invoke(self.db, "get_context", opts)
            self.assertEqual(
                [e["symbol"] for e in full["evidence"]], ["submit", "left", "right"]
            )
            # Fit only two excerpts, allowing for the size of the temporary path.
            opts["budget"] = (
                search._tokens(full) - search._tokens(full["evidence"][-1]) + 45
            )
            plain = api.invoke(self.db, "get_context", opts)
            self.assertEqual(
                [e["symbol"] for e in plain["evidence"]], ["submit", "left"]
            )
            if "==" in query:
                self.assertEqual(plain["assessment"]["status"], "missing_condition")
            else:
                self.assertEqual(
                    plain["assessment"],
                    {"status": "unverified", "unseen_literals": ["42"]},
                )
            pair = api.invoke(self.db, "get_context", dict(opts, behavioral=True))
            self.assertEqual(
                [e["symbol"] for e in pair["evidence"]], ["submit", "right"]
            )
            self.assertEqual([e["rank"] for e in pair["evidence"]], [1, 3])
            self.assertEqual(pair["assessment"]["status"], "unverified")
            self.assertEqual(pair["files"], plain["files"])
            self.assertIn("provenance", pair["files"][0])
            self.assertLessEqual(search._tokens(pair), pair["estimated_tokens"])
            self.assertLessEqual(pair["estimated_tokens"], opts["budget"])
            for entry in pair["evidence"]:
                self.assertEqual(entry["file"], 0)
                self.assertEqual(
                    entry["text"],
                    "\n".join(body.splitlines()[entry["start"] - 1 : entry["end"]]),
                )
            tiny = api.invoke(
                self.db, "get_context", dict(opts, behavioral=True, budget=256)
            )
            self.assertLessEqual(search._tokens(tiny), 256)
            # The root path length changes how many single lines still fit.
            # If the pair cannot fit, use normal excerpts without displacing
            # the higher-ranked left() in favor of a clipped right().
            fallback = api.invoke(self.db, "get_context", dict(opts, budget=256))
            self.assertEqual(tiny, fallback)

    def test_no_candidate_is_distinct_from_no_excerpt(self):
        opts = dict(assess=True, compact=True, intent="definition", repo=self.roots[0])
        empty = search.context(self.db, "unknownCharge", **opts)
        self.assertEqual(empty["assessment"], {"status": "no_candidates"})
        tiny = search.context(self.db, "long_invoice", 105, **opts)
        self.assertFalse(tiny["evidence"])
        self.assertEqual(tiny["assessment"], {"status": "no_excerpt"})
        self.assertLessEqual(search._tokens(tiny), 105)
