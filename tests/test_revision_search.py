import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from grephopper import api, index, revision_index, search, translation, vectors
from tests.test_tracking_git import git


class RevisionSearchTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        git(root, "init", "-qb", "main")
        (root / "retry.py").write_text("def retry_attempts():\n    return 3\n")
        (root / "test_retry.py").write_text("def test_retry_attempts(): pass\n")
        (root / "retry.md").write_text("# retry attempts\n")
        git(root, "add", ".")
        git(root, "commit", "-qm", "base")
        (root / "retry.py").write_text("def retry_attempts():\n    return 7\n")
        (root / "local.py").write_text("def local_only(): pass\n")
        self.root = str(root)
        self.cache = self.enterContext(revision_index.Cache())

    def test_text_and_citations_ignore_all_configured_models(self):
        with (
            patch.dict(
                os.environ,
                GREPHOPPER_TRANSLATE_DIR="translator",
                GREPHOPPER_E5_DIR="encoder",
                GREPHOPPER_EMBED_MODEL="ollama",
                GREPHOPPER_RERANK_DIR="reranker",
            ),
            patch.object(translation, "expand", side_effect=AssertionError),
            patch.object(
                search, "configured_embeddings", side_effect=AssertionError
            ) as models,
            patch.object(vectors, "local_reranker", side_effect=AssertionError),
            patch.object(index, "_read_file", side_effect=AssertionError),
            self.cache.snapshot(self.root, "HEAD") as (db, _),
        ):
            self.assertIsInstance(db, index.RevisionIndex)
            for diagnostics in (False, True):
                args = dict(
                    query="Как работает retry attempts в проекте?",
                    diagnostics=diagnostics,
                    source="code",
                    language="python",
                )
                result = api.invoke(db, "search", args)
                hits = result["hits"] if diagnostics else result
                self.assertEqual({hit["path"] for hit in hits}, {"retry.py"})
                source = api.invoke(db, "read", {"symbol_id": hits[0]["id"]})
                self.assertEqual(source["text"], "def retry_attempts():\n    return 3")
                context = api.invoke(db, "get_context", args)
                self.assertNotIn("query_translation", context)
                self.assertEqual(context["notes"], [])
                self.assertEqual(context["evidence"][0]["text"], source["text"])
                self.assertEqual(context["evidence"][0]["digest"], source["digest"])
            # Published project readers can recover from E5 exceptions, so
            # check the call count separately from the contents of the hits.
            models.assert_not_called()

    def test_scope_and_explicit_embedding_provider(self):
        provider = Mock()
        provider.embed_query.side_effect = AssertionError
        with self.cache.snapshot(self.root, "HEAD") as (db, _):
            hits = search.search(
                db, "retry_attempts", embeddings=provider, path_glob="test_*"
            )
            self.assertEqual({x["path"] for x in hits}, {"test_retry.py"})
            ctx = search.context(db, "retry", embeddings=provider, exclude_glob="*.py")
            self.assertEqual({x["path"] for x in ctx["evidence"]}, {"retry.md"})
            self.assertFalse(provider.mock_calls)
            self.assertFalse(api.invoke(db, "grep", {"query": "local_only"})["matches"])
