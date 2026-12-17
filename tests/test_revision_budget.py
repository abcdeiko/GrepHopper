import tempfile
import unittest
from pathlib import Path

from grephopper import api, revision_index, search
from tests.test_tracking_git import git


class RevisionBudgetTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        git(root, "init", "-qb", "main")
        (root / "retry.go").write_text("package retry\nconst maxAttempts = 3\n")
        git(root, "add", ".")
        git(root, "commit", "-qm", "base")
        self.sha = git(root, "rev-parse", "HEAD")
        self.root = str(root)
        self.cache = self.enterContext(revision_index.Cache())

    def context(self, revision, budget=256, query="maxAttempts", diagnostics=True):
        response = api.invoke_revision(
            self.cache,
            [self.root],
            "get_context",
            dict(
                query=query, revision=revision, budget=budget, diagnostics=diagnostics
            ),
        )
        self.assertEqual(response["repo"], self.root)
        self.assertEqual(response["revision"], revision)
        self.assertEqual(response["sha"], self.sha)
        result = response["result"]
        self.assertLessEqual(search._tokens(response), result["estimated_tokens"])
        self.assertLessEqual(result["estimated_tokens"], budget)
        return result

    def test_minimum_budget_keeps_the_citation_before_diagnostics(self):
        tag = "версия/" + "я" * 40
        git(self.root, "tag", tag)
        for revision in ("main", self.sha, tag):
            for diagnostics in (False, True):
                with self.subTest(revision=revision, diagnostics=diagnostics):
                    result = self.context(revision, diagnostics=diagnostics)
                    self.assertEqual(result["budget"], 256)
                    self.assertIn("maxAttempts = 3", result["evidence"][0]["text"])
        full = self.context(tag, budget=3000)
        self.assertIn("diagnostics", full)
        self.assertEqual(full["evidence"][0]["rank"], 1)

    def test_empty_and_compact_responses_still_include_the_commit(self):
        empty = self.context("HEAD", query="zzzyyyxxx")
        self.assertEqual(empty["evidence"], [])
        compact = self.context(self.sha, query="число" * 200)
        self.assertEqual(set(compact), {"estimated_tokens"})

    def test_long_unicode_ref_can_exceed_the_minimum_alone(self):
        tag = "/".join(["数" * 62] * 4)
        git(self.root, "tag", tag)
        with self.assertRaisesRegex(ValueError, "budget.*revision"):
            self.context(tag)
        self.assertTrue(self.context(tag, budget=1000)["evidence"])
