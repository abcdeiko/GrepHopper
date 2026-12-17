"""Regression checks for cross-project behavior queries and visible citations."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from grephopper import api, search, workspace
from tests.test_tracking_git import git


class BehaviorSearch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.a, self.b = str(base / "swift-app"), str(base / "mobile-app")
        sources = {
            "swift-app/Editor.swift": """
@MainActor final class LabelEditor {
    func commit() {
        service.createLabel(draft)
    }
}
""",
            "swift-app/Quick.swift": "func submit() { service.createLabel(title) }",
            "swift-app/Service.swift": """
func createLabel() { sendLabel(body) }
func sendLabel() { transport.send(request) }
""",
            "swift-app/CreateAlbumEditor.swift": "func createAlbum() { saveAlbum() }",
            "mobile-app/Screen.kt": (
                "class Screen {\n"
                + "    // save an editor setting\n" * 150
                + "    fun commit() {\n        if (closed) return\n"
                "        coordinator.saveTag(draft)\n    }\n}"
            ),
            "mobile-app/Quick.kt": "fun quick() { coordinator.saveTag(input) }",
            "mobile-app/Coordinator.kt": "fun saveTag() { worker.add(draft) }",
            "mobile-app/Store.kt": """
fun add() { repository.postTag(draft) }
fun postTag() { transport.send("POST", "/tags") }
fun update() { transport.send("PATCH", "/tags/1") }
""",
            "mobile-app/Tests/LabelEditorTest.kt": "fun sendLabelFixture() = LabelEditor()",
        }
        for path, body in sources.items():
            f = base / path
            f.parent.mkdir(exist_ok=True, parents=True)
            f.write_text(body)
        self.db = workspace.connect(base / "index.sqlite")
        self.addCleanup(self.db.close)
        workspace.refresh(self.db, [self.a, self.b], "native")
        env = patch.dict(
            "os.environ", GREPHOPPER_TRANSLATE_DIR="", GREPHOPPER_RERANK_DIR=""
        )
        env.start()
        self.addCleanup(env.stop)
        provider = patch.object(search, "configured_embeddings", return_value=None)
        provider.start()
        self.addCleanup(provider.stop)

    def excerpts(self, query, budget=3000, **kwargs):
        result = api.invoke(
            self.db, "get_context", dict(query=query, budget=budget, **kwargs)
        )
        self.assertLessEqual(search._tokens(result), result["estimated_tokens"])
        self.assertLessEqual(result["estimated_tokens"], budget)
        by_root = {}
        for row in result["evidence"]:
            lines = (Path(row["repo"]) / row["path"]).read_text().splitlines()
            self.assertEqual(
                row["text"], "\n".join(lines[row["start"] - 1 : row["end"]])
            )
            by_root.setdefault(row["repo"], []).append(row["text"])
        return {root: "\n".join(parts) for root, parts in by_root.items()}

    def assert_creation(self, text, repo):
        expected = (
            (
                "service.createLabel(draft)",
                "service.createLabel(title)",
                "sendLabel(body)",
                "transport.send(request)",
            )
            if repo == self.a
            else (
                "coordinator.saveTag(draft)",
                "coordinator.saveTag(input)",
                "worker.add(draft)",
                'send("POST"',
            )
        )
        for phrase in expected:
            self.assertIn(phrase, text)
        self.assertNotIn("createAlbum", text)
        self.assertNotIn("sendLabelFixture", text)
        self.assertNotIn("PATCH", text)

    def test_borrowed_identifiers_and_translated_actions(self):
        question = "Android mobile-app Kotlin создание метки createLabel SendLabel sendLabel LabelEditor"
        for query, options in [
            (question, {}),
            (question, dict(repo=self.b, language="kotlin", diagnostics=True)),
            ("Как создаётся метка?", dict(repo=self.b)),
            ("где сохраняют новую метку", dict(repo=self.b)),
            ("добавить метку", dict(repo=self.b)),
            ("create label", dict(repo=self.b)),
        ]:
            with self.subTest(query=query):
                result = self.excerpts(query, **options)
                self.assertEqual(set(result), {self.b})
                self.assert_creation(result[self.b], self.b)
                self.assertIn("if (closed)", result[self.b])
        result = self.excerpts("swift-app Swift создание метки createLabel", 2500)
        self.assertEqual(set(result), {self.a})
        self.assert_creation(result[self.a], self.a)

    def test_compare_and_missing_side(self):
        gap = search.context(self.db, "createLabel", repo=self.b)
        self.assertFalse(gap["evidence"])
        self.assertIn("scope", gap["limitations"][0])
        for budget in (3000, 5500):
            result = self.excerpts(
                "Сравни создание меток в swift-app и mobile-app", budget
            )
            for repo in (self.a, self.b):
                self.assert_creation(result[repo], repo)
        result = search.context(
            self.db, "POST /tags", intent="compare", repos=[self.a, self.b]
        )
        self.assertIn(self.a, result["limitations"][0])
        self.assertEqual({e["repo"] for e in result["evidence"]}, {self.b})

    def test_minimum_budget_preserves_exact_evidence_with_diagnostics(self):
        for root, query, intent, text in [
            (self.a, "LabelEditor", "auto", "class LabelEditor"),
            (self.a, "LabelEditor", "definition", "class LabelEditor"),
            (self.b, "POST /tags", "auto", 'send("POST", "/tags")'),
        ]:
            with self.subTest(query=query, intent=intent):
                result = search.context(
                    self.db, query, 256, repo=root, intent=intent, diagnostics=True
                )
                self.assertLessEqual(search._tokens(result), 256)
                self.assertFalse(result["limitations"])
                first = result["evidence"][0]
                self.assertEqual(first["rank"], 1)
                self.assertIn(text, first["text"])

    def test_diagnostics_follow_the_same_symbol_and_lines(self):
        result = search.search(self.db, "LabelEditor", diagnostics=True)
        self.assertEqual(result["diagnostics"]["identifiers"], 1)
        top = result["hits"][0]
        self.assertEqual((top["rank"], top["role"]), (1, "declaration"))
        self.assertTrue(top["lexical_rank"])
        context = search.context(self.db, "LabelEditor", diagnostics=True)
        first = context["evidence"][0]
        self.assertEqual(first["symbol_id"], top["id"])
        self.assertEqual(first["rank"], 1)
        self.assertFalse(first["truncated"])
        self.assertEqual(
            first["text"], workspace.read(self.db, symbol_id=top["id"])["text"]
        )

    def test_api_provenance_follows_each_root_and_fits_the_budget(self):
        git(self.b, "init", "-q", "-b", "feature/tags")
        git(self.b, "add", ".")
        git(self.b, "commit", "-qm", "tags")
        head = git(self.b, "rev-parse", "HEAD")
        workspace.refresh(self.db, [self.a, self.b], "native")
        for query, roots, budget in (
            ("Сравни создание меток в swift-app и mobile-app", {self.a, self.b}, 3000),
            ("POST /tags", {self.b}, 256),
        ):
            for diagnostics in (False, True):
                args = dict(query=query, diagnostics=diagnostics)
                found = api.invoke(self.db, "search", args)
                hits = found["hits"] if diagnostics else found
                context = api.invoke(self.db, "get_context", dict(args, budget=budget))
                self.assertLessEqual(
                    search._tokens(context), context["estimated_tokens"]
                )
                self.assertLessEqual(context["estimated_tokens"], budget)
                for rows in (hits, context["evidence"]):
                    self.assertEqual({row["repo"] for row in rows}, roots)
                    for row in rows:
                        info = row["provenance"]
                        if row["repo"] == self.b:
                            self.assertEqual(info["head"], head)
                            self.assertEqual(info["file_state"], "matches_head")
                        else:
                            self.assertEqual(info["source"], "directory")
                            self.assertIsNone(info["head"])
                if budget == 256:
                    self.assertIn(
                        'send("POST", "/tags")', context["evidence"][0]["text"]
                    )
                elif diagnostics:
                    self.assertIn("diagnostics", context)
                    self.assertEqual(context["evidence"][0]["rank"], 1)
