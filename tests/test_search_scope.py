import tempfile
import unittest
from pathlib import Path

from grephopper import api, search, workspace
from tests.test_search import FakeEmbeddings


class ScopedRetrieval(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.a, self.b = base / "site-a", base / "site-b"
        self.a.mkdir()
        self.b.mkdir()
        (self.a / "cart.py").write_text("def openBasket(): return onlyRemote()\n")
        (self.b / "order.py").write_text("def onlyRemote(): return 'remote'\n")
        (self.b / "APITests").mkdir()
        (self.b / "APITests/Model.swift").write_text("func check() { onlyRemote() }")
        (self.b / "HTTPTests.swift").write_text("func testAPI() { onlyRemote() }")
        (self.b / "Docs.md").write_text("# onlyRemote\n")
        self.db = workspace.connect(base / "index.sqlite")
        self.addCleanup(self.db.close)
        workspace.refresh(self.db, [self.a, self.b], "native")

    def test_scoped_grep_handles_acronyms_and_keeps_documentation_distinct(self):
        for source, expected in [
            ("code", {"order.py"}),
            ("tests", {"APITests/Model.swift", "HTTPTests.swift"}),
            ("docs", {"Docs.md"}),
        ]:
            hits = workspace.grep(
                self.db, "onlyRemote", repo=str(self.b), source=source
            )
            self.assertEqual({row["path"] for row in hits["matches"]}, expected)

    def test_before_limit_and_graph_expansion(self):
        # Higher scoring and more numerous declarations outside the selected path.
        for n in range(50):
            (self.b / f"noise{n}.py").write_text("def openBasket(): return 1\n")
        workspace.refresh(self.db, [self.a, self.b], "native")
        hits = api.invoke(
            self.db, "search", dict(query="openBasket", limit=1, repo=str(self.a))
        )
        self.assertEqual([x["path"] for x in hits], ["cart.py"])
        result = search.context(
            self.db, "onlyRemote", source="code", exclude_glob="order.*"
        )
        self.assertEqual({row["path"] for row in result["evidence"]}, {"cart.py"})
        result = search.context(
            self.db, "onlyRemote", repo=str(self.b), path_glob="**/order.py"
        )
        self.assertEqual({row["path"] for row in result["evidence"]}, {"order.py"})

    def test_definitions_and_calls_keep_distinct_roles(self):
        hits = search.search(self.db, "onlyRemote")
        self.assertEqual(
            (hits[0]["role"], hits[0]["name"]), ("declaration", "onlyRemote")
        )
        self.assertEqual(search.search(self.db, "onlyRem", intent="definition"), [])
        callers = search.search(self.db, "Кто вызывает onlyRemote в тестах?")
        self.assertEqual({hit["name"] for hit in callers}, {"check", "testAPI"})
        self.assertEqual({hit["role"] for hit in callers}, {"call"})
        hits = search.search(self.db, "onlyRemote", intent="usages", repo=str(self.a))
        self.assertEqual([hit["name"] for hit in hits], ["openBasket"])
        gap = search.context(
            self.db, "onlyRemote", repo=str(self.a), intent="definition"
        )
        self.assertFalse(gap["evidence"])
        self.assertIn("scope", gap["limitations"][0])

    def test_explicit_scope_takes_precedence_over_the_query(self):
        query = "site-a onlyRemote"
        result = search.context(self.db, query)
        self.assertEqual({x["repo"] for x in result["evidence"]}, {str(self.a)})
        result = search.context(self.db, query, repo=str(self.b))
        self.assertEqual({x["repo"] for x in result["evidence"]}, {str(self.b)})

    def test_text_hint_does_not_hide_unrelated_names_or_relax_an_explicit_scope(self):
        db = self.db
        parent = self.a.parent
        roots = [parent / name for name in ("model", "client", "server")]
        for root in roots:
            root.mkdir()
            (root / "worker.py").write_text("def helper(): pass")
        (roots[1] / "app.py").write_text("class Model: pass\ndef sendPayment(): pass")
        db = workspace.connect(parent / "second.sqlite")
        self.addCleanup(db.close)
        workspace.refresh(db, roots, "native")
        self.assertEqual(search.search(db, " Model ")[0]["name"], "Model")
        query = "Where does sendPayment contact the server?"
        self.assertEqual(search.search(db, query)[0]["name"], "sendPayment")
        query = "repo server sendPayment"
        result = search.context(db, query, intent="definition", language="python")
        self.assertIn("other repositories", result["limitations"][0])
        self.assertFalse(
            search.search(db, query, intent="definition", repo=str(roots[2]))
        )

    def test_verified_note_and_warm_vectors_cannot_escape_scope(self):
        workspace.remember(
            self.db,
            "onlyRemote",
            "private note",
            [dict(path="order.py"), dict(path="HTTPTests.swift")],
            verified=True,
        )
        provider = FakeEmbeddings()
        for opts, expected in [
            (
                dict(repo=str(self.b), source="tests"),
                {"APITests/Model.swift", "HTTPTests.swift"},
            ),
            (dict(repo=str(self.a)), {"cart.py"}),
            (dict(repo=str(self.b), language="python"), {"order.py"}),
            (dict(repo="/absent"), set()),
        ]:
            result = search.context(self.db, "onlyRemote", embeddings=provider, **opts)
            self.assertFalse(result["notes"])
            self.assertEqual({x["path"] for x in result["evidence"]}, expected)
            if not expected:
                self.assertTrue(result["limitations"])
        with self.assertRaisesRegex(ValueError, "repo"):
            search.search(self.db, "anything", repo=str(self.a), repos=[str(self.b)])
