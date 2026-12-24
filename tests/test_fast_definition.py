"""A direct definition uses the same scoped, refreshed declaration as ranking."""

import sqlite3
import unittest
from unittest.mock import patch

from grephopper import api, index, search
from tests.test_search import FakeEmbeddings


class FastDefinition(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch.dict(
                "os.environ",
                GREPHOPPER_EMBED_MODEL="",
                GREPHOPPER_E5_DIR="",
                GREPHOPPER_TRANSLATE_DIR="",
                GREPHOPPER_RERANK_DIR="",
            )
        )
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        index.init(self.db)
        self.db.executescript("""
            INSERT INTO files VALUES
                ('/app', 'store.py', 'a', 'class Store:
                    def loadItem(self): return 1
                    def openCart(self): pass'),
                ('/api', 'tests/store.ts', 'b', 'function openCart() {}');
            INSERT INTO symbols VALUES
                ('store','/app','store.py','Store','class',1,3,''),
                ('item','/app','store.py','loadItem','function',2,2,'Read one item'),
                ('cart','/app','store.py','openCart','function',3,3,''),
                ('test','/api','tests/store.ts','openCart','function',1,1,'');
        """)

    def lookup(
        self, query="loadItem", *, fast=True, intent="definition", limit=1, **kw
    ):
        return search.search(
            self.db, query, fast=fast, intent=intent, limit=limit, **kw
        )

    def test_cold_then_warm_skips_ranking_and_preserves_metadata(self):
        def provenance(repo, path):
            return {"repo": repo, "path": path}

        model = FakeEmbeddings()
        with (
            patch.object(search, "_lexical", side_effect=AssertionError),
            patch.object(search, "_query_embeddings", side_effect=AssertionError),
            patch.object(search, "_vector_scores", side_effect=AssertionError),
        ):
            [hit] = self.lookup(_provenance=provenance)
            self.assertEqual(
                self.lookup(embeddings=model, _provenance=provenance), [hit]
            )
        self.assertEqual(model.document_queries, 0)
        self.assertIsNone(self.db.execute("SELECT 1 FROM retrieval_vectors").fetchone())
        self.assertEqual(hit["qualified_name"], "Store.loadItem")
        self.assertEqual(hit["role"], "declaration")
        self.assertTrue(hit["matched_terms"])
        [ranked] = self.lookup(fast=False, _provenance=provenance)
        self.assertGreater(ranked["score"], 3.0)
        self.assertEqual(hit, dict(ranked, score=3.0, reasons=["exact identifier"]))

    def test_uniqueness_is_scoped_before_lookup(self):
        for expected, options in [
            ("cart", dict(repo="/app")),
            ("test", dict(repos=["/api"])),
            ("cart", dict(language="python")),
            ("test", dict(path_glob="tests/*")),
            ("cart", dict(exclude_glob="tests/*")),
            ("test", dict(source="tests")),
        ]:
            with (
                self.subTest(**options),
                patch.object(search, "_lexical", side_effect=AssertionError),
            ):
                [hit] = self.lookup("openCart", **options)
                self.assertEqual(hit["id"], expected)
        self.assertEqual(self.lookup(repos=[]), [])
        self.assertEqual(self.lookup(repo="/api"), [])
        self.assertEqual(self.lookup(exclude_glob="*.py"), [])

    def test_api_opt_in_uses_active_root_and_preserves_provenance(self):
        self.db.execute(
            "INSERT INTO fc_repo_provenance(repo,source) SELECT repo,'local' FROM files"
        )
        args = dict(
            query="openCart", intent="definition", limit=1, active_path="/app/store.py"
        )
        [ranked] = api.invoke(self.db, "search", args)
        [direct] = api.invoke(self.db, "search", dict(args, fast=True))
        self.assertEqual(direct["id"], "cart")
        self.assertIn("provenance", direct)
        self.assertGreater(ranked["score"], 3.0)
        self.assertEqual(direct, dict(ranked, score=3.0, reasons=["exact identifier"]))
        with self.assertRaisesRegex(ValueError, "boolean"):
            api.invoke(self.db, "search", dict(args, fast="false"))

    def test_one_letter_name_can_have_no_indexed_terms(self):
        self.db.execute("UPDATE symbols SET name='x' WHERE id='item'")
        with patch.object(search, "_lexical", side_effect=AssertionError):
            [hit] = self.lookup("x")
        self.assertEqual(hit["matched_terms"], [])
        self.assertEqual(hit["id"], "item")

    def test_lexical_bypasses_models_even_after_ambiguous_fast_lookup(self):
        opts = dict(query="openCart", intent="definition", limit=1, fast=True)
        question = dict(query="Где читают item из Store?", behavioral=True)
        normal = [
            (tool, args, api.invoke(self.db, tool, args))
            for tool, args in (
                ("search", opts),
                ("search", question),
                ("get_context", question),
                ("search", dict(query="openCart", intent="compare")),
            )
        ]
        with (
            patch.dict("os.environ", GREPHOPPER_RERANK_DIR="/not-a-model"),
            patch("grephopper.translation.expand", side_effect=AssertionError),
            patch.object(search, "_query_embeddings", side_effect=AssertionError),
            patch("grephopper.vectors.local_reranker", side_effect=AssertionError),
        ):
            for tool, args, expected in normal:
                with self.subTest(tool=tool, args=args):
                    self.assertTrue(expected)
                    result = api.invoke(self.db, tool, dict(args, lexical=True))
                    self.assertEqual(result, expected)
            model = FakeEmbeddings()
            self.lookup("openCart", lexical=True, embeddings=model)
            self.assertEqual(model.document_queries, 0)
        with patch.object(search, "configured_embeddings", return_value=None) as load:
            self.lookup("openCart")
            load.assert_called_once_with()

    def test_full_ranking_for_ambiguous_or_unsupported_queries(self):
        for query, options in [
            ("openCart", {}),
            ("unknownName", {}),
            ("Store.loadItem", {}),
            ("Other::loadItem", {}),
            ("loadItem()", {}),
            ("find loadItem and openCart", {}),
            ("loadItem", dict(limit=2)),
            ("loadItem", dict(diagnostics=True)),
            ("loadItem", dict(intent="auto")),
            ("loadItem", dict(intent="compare")),
            ("loadItem", dict(intent="usages")),
            ("loadItem", dict(intent="tests")),
            ("GET /cart", dict(intent="auto", diagnostics=True)),
        ]:
            with self.subTest(query=query, **options):
                ranked = self.lookup(query, fast=False, **options)
                self.assertEqual(self.lookup(query, **options), ranked)

    def test_ambiguity_loads_configured_model_and_populates_cache(self):
        model = FakeEmbeddings()
        with patch.object(search, "configured_embeddings", return_value=model) as load:
            [hit] = self.lookup("openCart")
            load.assert_called_once_with()
        self.assertGreater(model.document_queries, 0)
        self.assertIn("embedding: cosine similarity", hit["reasons"])
        self.assertEqual([hit], self.lookup("openCart", fast=False, embeddings=model))

    def test_verified_note_preserves_full_score_until_stale(self):
        self.db.executescript("""
            CREATE TABLE notes(id TEXT, title TEXT, body TEXT, status TEXT);
            CREATE TABLE note_sources(note_id TEXT, repo TEXT, path TEXT, digest TEXT);
            INSERT INTO notes VALUES ('n', 'loadItem', '', 'verified');
            INSERT INTO note_sources VALUES ('n', '/app', 'store.py', 'a');
        """)
        [hit] = self.lookup()
        self.assertIn("note: loadItem", hit["reasons"])
        self.assertEqual([hit], self.lookup(fast=False))
        self.db.execute("UPDATE note_sources SET digest='old'")
        self.assertEqual(self.lookup()[0]["reasons"], ["exact identifier"])

    def test_refresh_handles_renames_and_excludes_text_chunks(self):
        [before] = self.lookup()
        self.db.execute("UPDATE symbols SET name='newName' WHERE id='item'")
        self.assertEqual(self.lookup(), [])
        [after] = self.lookup("newName")
        self.assertEqual(after["id"], before["id"])
        self.assertEqual(after["qualified_name"], "Store.newName")
        for kind in ("file", "section", "chunk"):
            self.db.execute("UPDATE symbols SET kind=? WHERE id='item'", (kind,))
            self.assertEqual(self.lookup("newName"), [])

    def test_read_only_revision_uses_published_postings(self):
        expected = self.lookup()
        self.db.commit()
        snapshot = sqlite3.connect(":memory:", factory=index.RevisionIndex)
        self.addCleanup(snapshot.close)
        self.db.backup(snapshot)
        snapshot.row_factory = sqlite3.Row
        snapshot.execute("PRAGMA query_only=ON")
        hits = search.search(
            snapshot, "loadItem", intent="definition", limit=1, fast=True
        )
        self.assertEqual(hits, expected)
