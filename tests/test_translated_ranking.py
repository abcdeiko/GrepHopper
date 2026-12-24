"""Exercise the local E5 + Marian path without loading optional models."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from grephopper import search, translation, vectors, workspace


class ConstantEmbeddings:
    identity = "fixture:uniform"

    def __init__(self):
        self.queries = []

    def embed(self, texts):
        return [[1.0, 0.0] for _ in texts]

    def embed_query(self, texts):
        self.queries.append(texts)
        return self.embed(texts)


class LocalEmbeddings(ConstantEmbeddings, vectors.LocalE5):
    pass


@patch.dict(
    "os.environ",
    GREPHOPPER_E5_DIR="",
    GREPHOPPER_EMBED_MODEL="",
    GREPHOPPER_RERANK_DIR="",
    GREPHOPPER_TRANSLATE_DIR="",
)
class TranslatedRanking(unittest.TestCase):
    query = "Где очередь сохраняет сообщения в журнал?"
    english = "Where does the line save messages to the log?"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.root = root = base / "events"
        root.mkdir()
        (root / "worker.py").write_text(
            "class Queue:\n"
            "    def save(self, message):\n"
            '        """Persist the queue message to the log."""\n'
            "        log.write(message)\n"
        )
        (root / "ui.py").write_text("def display(message):\n    print(message)\n")
        self.db = workspace.connect(base / "index.sqlite")
        self.addCleanup(self.db.close)
        workspace.refresh(self.db, [str(root)], "native")
        self.provider = LocalEmbeddings()

    def test_scoped_code_supplies_hints_only_to_the_second_e5_input(self):
        with patch.object(translation, "expand", return_value=self.english):
            hits = search.search(self.db, self.query, embeddings=self.provider)
            result = search.context(self.db, self.query, embeddings=self.provider)
            filtered = search.search(
                self.db, self.query, path_glob="ui.py", embeddings=self.provider
            )
        self.assertEqual(hits[0]["qualified_name"], "Queue.save")
        self.assertIn("technical terms in declaration", hits[0]["reasons"])
        self.assertEqual(result["query_translation"], self.english)
        self.assertEqual([h["path"] for h in filtered], ["ui.py"])
        self.assertEqual(len(self.provider.queries), 3)
        for original, expanded in self.provider.queries[:2]:
            self.assertEqual(original, self.query)
            self.assertTrue(expanded.endswith(self.english))
            self.assertIn("queue", expanded.removesuffix(self.english))
        self.assertEqual(self.provider.queries[-1], [self.query, self.english])

    def test_literal_clue_in_a_grouped_question_precedes_inferred_aliases(self):
        q = "Где очередь сохраняет сообщения в журнал log?"
        with patch.object(translation, "expand", return_value=self.english):
            hits = search.search(self.db, q, embeddings=self.provider)
        self.assertEqual(self.provider.queries, [[q, self.english]])
        self.assertIn("log", hits[0]["matched_terms"])
        self.assertIn("Russian description: concept coverage", hits[0]["reasons"])
        for hit in hits:
            self.assertNotIn("technical terms in declaration", hit["reasons"])

    def test_other_profiles_and_explicit_targets_keep_their_scores(self):
        other = ConstantEmbeddings()
        with patch.object(translation, "expand", return_value=self.english):
            for options in ({"source": "code"}, {"intent": "definition"}, {}):
                q = self.query if "source" in options else "Queue.save " + self.query
                with self.subTest(options=options):
                    self.assertEqual(
                        search.search(self.db, q, embeddings=self.provider, **options),
                        search.search(self.db, q, embeddings=other, **options),
                    )
                    self.assertEqual(self.provider.queries[-1], [q, self.english])
            with (
                patch.dict("os.environ", GREPHOPPER_RERANK_DIR="fixture"),
                patch.object(vectors, "local_reranker") as reranker,
            ):
                reranker.return_value.scores.side_effect = lambda q, texts: (
                    [0] * len(texts)
                )
                self.assertEqual(
                    search.search(self.db, self.query, embeddings=self.provider),
                    search.search(self.db, self.query, embeddings=other),
                )
                self.assertTrue(reranker.called)
            search.search(self.db, self.query, embeddings=other)
            self.assertEqual(other.queries[-1], [self.query, self.english])

        for q in (self.query, self.english, "Queue.save()"):
            self.assertEqual(
                search.search(self.db, q, embeddings=self.provider),
                search.search(self.db, q, embeddings=other),
            )
            self.assertEqual(self.provider.queries[-1], [q])

    def test_comparisons_and_research_keep_unmodified_translations(self):
        second = self.root.parent / "mirror"
        second.mkdir()
        (second / "mirror.py").write_text(
            "def save(queue, message):\n    queue.log(message)\n"
        )
        roots = [str(self.root), str(second)]
        db = workspace.connect(self.root.parent / "compare.sqlite")
        self.addCleanup(db.close)
        workspace.refresh(db, roots, "native")
        with patch.object(translation, "expand", return_value=self.english):
            compared = search.search(
                db, self.query, intent="compare", embeddings=self.provider
            )
            self.assertEqual({h["repo"] for h in compared[:2]}, set(roots))
            search.context(
                self.db, self.query, mode="research", embeddings=self.provider
            )
            self.assertEqual(self.provider.queries, [[self.query, self.english]] * 3)

    def test_only_confirmed_missing_terms_within_the_prefix_are_used(self):
        terms = search._missing_terms(self.query, self.english)
        self.assertEqual(terms["queue"], "queue")
        self.assertNotIn("save", terms)
        hits = {i: ["save"] for i in range(5)}
        hits[5] = ["queue"]
        self.assertEqual(
            search._vector_translation(self.english, terms, hits), self.english
        )
        hits[0] = ["queue", "queue", "save"]
        self.assertEqual(
            search._vector_translation(self.english, terms, hits),
            "queue. " + self.english,
        )

    def test_one_file_and_its_tests_are_not_independent_support(self):
        (self.root / "test_worker.py").write_text(
            "def test_save(queue, message):\n    queue.save(message)\n"
        )
        workspace.refresh(self.db, [str(self.root)], "native")
        with patch.object(translation, "expand", return_value=self.english):
            options = {"exclude_glob": "ui.py", "limit": 5}
            actual = search.search(
                self.db, self.query, embeddings=self.provider, **options
            )
            previous = search.search(
                self.db, self.query, embeddings=ConstantEmbeddings(), **options
            )
        self.assertEqual(self.provider.queries, [[self.query, self.english]])
        prior = {h["id"]: h for h in previous}
        self.assertEqual({h["id"] for h in actual}, prior.keys())
        tests = [h for h in actual if h["path"] == "test_worker.py"]
        self.assertTrue(tests)
        for hit in actual:
            old = prior[hit["id"]]
            if hit["path"] == "test_worker.py":
                self.assertLess(hit["score"], old["score"])
            else:
                self.assertEqual(hit, old)

    def test_explicit_tests_keep_their_weight(self):
        (self.root / "test_worker.py").write_text(
            "def test_save(queue, message):\n    queue.save(message)\n"
        )
        workspace.refresh(self.db, [str(self.root)], "native")
        with patch.object(translation, "expand", return_value=self.english):
            for q, options in [
                (self.query, {"source": "tests"}),
                ("В каких тестах " + self.query, {}),
            ]:
                with self.subTest(q=q):
                    results = search.search(
                        self.db, q, embeddings=self.provider, **options
                    )
                    self.assertTrue(any(h["path"] == "test_worker.py" for h in results))
                    self.assertEqual(
                        results,
                        search.search(
                            self.db, q, embeddings=ConstantEmbeddings(), **options
                        ),
                    )
                    self.assertEqual(self.provider.queries[-1], [q, self.english])

    def test_independent_support_is_local_to_a_repository(self):
        other = self.root.parent / "other"
        other.mkdir()
        (other / "other.py").write_text("def store(message): return message\n")
        (self.root / "extra.py").write_text("def archive(message): return message\n")
        (self.root / "test_worker.py").write_text("def test_save(): pass\n")
        db = workspace.connect(self.root.parent / "multi.sqlite")
        self.addCleanup(db.close)
        workspace.refresh(db, [str(self.root), str(other)], "native")
        search.prepare_postings(db)
        ids = dict(
            db.execute(
                "SELECT path,id FROM retrieval_docs WHERE kind IN ('function','method')"
            )
        )

        def supported(*paths):
            return search._implementation_support(db, [ids[p] for p in paths])

        self.assertFalse(supported("worker.py", "other.py"))
        self.assertTrue(supported("worker.py", "ui.py"))
        self.assertFalse(supported("worker.py", "ui.py", "test_worker.py"))
        self.assertTrue(supported("worker.py", "ui.py", "extra.py", "test_worker.py"))

    def add_candidates(self):
        for shard in range(6):
            (self.root / f"archive_{shard}.py").write_text(
                "".join(
                    f"def log_entry_{i}(queue, message):\n    queue.save(message)\n\n"
                    for i in range(15)
                )
            )
        workspace.refresh(self.db, [str(self.root)], "native")

    def test_shared_cache_fills_the_same_documents_before_switching_profiles(self):
        self.add_candidates()
        other = workspace.connect(self.root.parent / "other.sqlite")
        self.addCleanup(other.close)
        workspace.refresh(other, [str(self.root)], "native")
        with patch.object(translation, "expand", return_value=self.english):
            search.search(self.db, self.query, limit=5, embeddings=self.provider)
            search.search(other, self.query, limit=5, embeddings=ConstantEmbeddings())
        self.assertIn("queue", self.provider.queries[0][1])
        sql = "SELECT id FROM retrieval_vectors ORDER BY id"
        cached = [r[0] for r in self.db.execute(sql)]
        self.assertEqual(len(cached), 64)
        self.assertEqual(cached, [r[0] for r in other.execute(sql)])
        self.assertEqual(
            search.search(self.db, self.english, embeddings=self.provider),
            search.search(other, self.english, embeddings=self.provider),
        )

    def test_russian_stop_words_do_not_narrow_the_english_cache_candidates(self):
        question = "Где и как работает reserve sender address expiry?"
        english = "Where and how does reserve sender address expiry work?"
        for part in range(2):
            (self.root / f"shipping_{part}.py").write_text(
                "".join(f"def reserve_sender_{i}(): pass\n" for i in range(62))
                + "".join(
                    f"def apply_{i}(data):\n"
                    "    reserve(data.sender, data.address, data.expiry)\n"
                    for i in range(18)
                )
                + "".join(f"def unrelated_{i}(): pass\n" for i in range(70))
            )
        other = workspace.connect(self.root.parent / "plain.sqlite")
        self.addCleanup(other.close)
        for db in (self.db, other):
            workspace.refresh(db, [str(self.root)], "native")
        with patch.object(translation, "expand", return_value=english):
            old = search.search(
                other, question, limit=32, embeddings=ConstantEmbeddings()
            )
            current = search.search(
                self.db, question, limit=32, embeddings=self.provider
            )
        sql = "SELECT id FROM retrieval_vectors ORDER BY id"
        self.assertEqual(
            [r[0] for r in other.execute(sql)], [r[0] for r in self.db.execute(sql)]
        )
        self.assertEqual(current, old)
        self.assertEqual(
            search.search(self.db, "unspecified", embeddings=self.provider),
            search.search(other, "unspecified", embeddings=self.provider),
        )

    def test_translated_prefix_is_stable_across_common_limits(self):
        self.add_candidates()
        with (
            patch.object(translation, "expand", return_value=self.english),
            patch.object(search, "configured_embeddings", return_value=self.provider),
        ):
            search.prewarm(self.db)
            short = search.search(self.db, self.query, limit=5)
            self.assertIn("queue", self.provider.queries[0][1])
            for limit in (10, 32, 40):
                hits = search.search(self.db, self.query, limit=limit)
                self.assertEqual(len(hits), limit)
                self.assertEqual(hits[:5], short)
            self.assertEqual(len(search.search(self.db, self.query, limit=60)), 60)

    def test_vector_confidence_uses_a_fixed_neighborhood(self):
        weight = search._translation_confidence
        self.assertEqual(weight({}), 1)
        self.assertEqual(weight(dict.fromkeys(range(39), 0.8)), 1)
        scores = dict.fromkeys(range(40), 0.8)
        self.assertEqual(weight(scores), 0.5)
        scores[0] = 0.83
        self.assertAlmostEqual(weight(scores), 0.75)
        scores[40] = 0.3
        self.assertAlmostEqual(weight(scores), 0.75)
        scores[0] = 1.0
        self.assertEqual(weight(scores), 1)
        self.assertEqual(weight(dict.fromkeys(range(40), 1.0)), 1)
