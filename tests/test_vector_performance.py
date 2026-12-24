import sqlite3
import struct
import unittest
from unittest.mock import patch

from grephopper import index, search
from grephopper.scope import make_scope


class Embeddings:
    identity = "fixture"

    def __init__(self):
        self.batches = []

    def embed_query(self, texts):
        return [[1.0, 0.0] for _ in texts]

    def embed(self, texts):
        self.batches.append(texts)
        return self.embed_query(texts)


class VectorPerformance(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        index.init(self.db)
        search.prepare_postings(self.db)
        self.provider = Embeddings()

    def add(self, repo, count, paths=("src/main.py",)):
        self.db.executemany(
            "INSERT INTO retrieval_docs VALUES (?,?,?,'','','',1,1,'','')",
            (
                (f"{repo}{i:04}", repo, paths[i % len(paths)])
                for i in reversed(range(count))
            ),
        )

    def warm(self, provider="fixture"):
        self.db.execute(
            "INSERT OR IGNORE INTO retrieval_vectors SELECT ?,id,? FROM retrieval_docs",
            (provider, struct.pack("<ff", 1, 0)),
        )

    def scores(self, scope, lexical=()):
        return search._vector_scores(
            self.db, self.provider, "query", lexical, scope, 2000
        )

    def test_selectivity_uses_current_provider_coverage(self):
        self.add("small", 40)
        self.add("large", 960)
        self.warm("other")
        small = make_scope(repo="small")

        def plan(scope):
            return search._vector_plan(self.db, self.provider.identity, scope)

        self.assertEqual(plan(small), "join")
        self.warm()
        self.assertEqual(plan(small), "seek")
        for scope in (None, make_scope(source="code"), make_scope(repo="large")):
            self.assertEqual(plan(scope), "join")
        self.db.execute(
            "DELETE FROM retrieval_vectors WHERE provider='fixture' AND id LIKE 'large%' AND id > 'large0100'"
        )
        self.assertEqual(plan(small), "scan")
        actual = self.scores(small)
        with patch.object(search, "_vector_plan", return_value="join"):
            self.assertEqual(list(actual.items()), list(self.scores(small).items()))
        self.db.execute("DELETE FROM retrieval_vectors WHERE id LIKE 'large%'")
        self.assertEqual(plan(small), "join")

    def test_sparse_provider_does_not_scan_an_unrelated_cache(self):
        self.add("small", 25)
        self.warm()
        self.add("other", 10000)
        self.warm("old")
        # Stop a full scan even if all the foreign rows precede the active IDs.
        ticks = 0

        def stop():
            nonlocal ticks
            ticks += 1
            return ticks > 150

        self.db.set_progress_handler(stop, 100)
        try:
            scope = make_scope(repo="small")
            self.assertEqual(search._vector_plan(self.db, "fixture", scope), "join")
        finally:
            self.db.set_progress_handler(None, 0)

    def test_plan_boundaries_keep_invalid_vectors_outside_the_scope(self):
        self.add("app", 4, ("main.py", "main.js"))
        self.warm()
        self.db.execute(
            "UPDATE retrieval_vectors SET vector=zeroblob(12) WHERE id='app0001'"
        )
        self.db.execute("DELETE FROM retrieval_vectors WHERE id='app0002'")
        self.add("other", 30)
        self.warm("alpha")
        self.warm("zulu")
        self.db.execute(
            "UPDATE retrieval_vectors SET vector=x'00' WHERE provider!='fixture'"
        )
        scope = make_scope(repo="app", language="python")
        empty = make_scope(repo="app", language="rust")

        # The first query fills the one missing app vector before selecting a plan.
        for covered, plan in (
            (7, "join"),
            (8, "join"),
            (9, "scan"),
            (31, "scan"),
            (32, "scan"),
            (33, "seek"),
        ):
            with self.subTest(covered=covered):
                self.db.execute(
                    """INSERT OR IGNORE INTO retrieval_vectors
                       SELECT 'fixture',id,x'00' FROM retrieval_docs
                       WHERE repo='other' ORDER BY id LIMIT ?""",
                    (covered - 4,),
                )
                self.assertEqual(list(self.scores(scope)), ["app0002", "app0000"])
                self.assertEqual(
                    search._vector_plan(self.db, self.provider.identity, scope), plan
                )
                self.assertEqual(self.scores(empty), {})

    def test_narrow_scope_filters_before_scoring_and_visits_less_data(self):
        paths = ("src/a.py", "src/b.js", "src/skip.py", "src/test_a.py", "lib/a.py")
        self.add("a", 10, paths)
        self.add("b", 5, paths)
        self.add("other", 2048)
        self.warm()
        self.db.execute("UPDATE retrieval_vectors SET vector=x'00' WHERE id='a0001'")
        self.db.execute("INSERT INTO retrieval_vectors VALUES ('other','a0000',x'00')")
        scope = make_scope(
            repos=["b", "a"],
            language="python",
            path_glob="src/*",
            exclude_glob="*/skip.py",
            source="code",
        )

        def measure():
            ticks = 0

            def tick():
                nonlocal ticks
                ticks += 1

            self.db.set_progress_handler(tick, 100)
            try:
                scores = self.scores(scope)
            finally:
                self.db.set_progress_handler(None, 0)
            self.assertEqual(list(scores), ["b0000", "a0005", "a0000"])
            return ticks

        work = measure()
        with patch.object(search, "_vector_plan", return_value="join"):
            self.assertLess(work, measure())
        self.assertEqual(self.scores(make_scope(repos=[])), {})
        self.assertEqual(self.scores(make_scope(repo="missing")), {})

    def test_scores_and_ties_match_across_the_1024_row_batch_boundary(self):
        self.add("small", 1027)
        self.add("other", 9000)
        self.warm()
        self.db.execute(
            "UPDATE retrieval_vectors SET vector=? WHERE id IN ('small0000','small1025')",
            (struct.pack("<ff", 0.6, 0.8),),
        )
        small = make_scope(repo="small")
        actual = self.scores(small)
        with patch.object(search, "_vector_plan", return_value="join"):
            reference = self.scores(small)
        self.assertEqual(list(actual.items()), list(reference.items()))
        self.assertEqual(len(actual), 1027)
        self.assertEqual(list(actual)[-2:], ["small1025", "small0000"])
        self.assertEqual(self.provider.batches, [])

    def test_partial_cache_fills_priority_first_and_only_inside_scope(self):
        self.add("other", 2000)
        self.warm()
        self.add("app", 100)
        self.add("skip", 1)
        self.warm("other")
        scope = make_scope(repo="app")
        ids = [f"app{i:04}" for i in range(100)]
        seeds = ["skip0000", ids[2], *reversed(ids[60:])]
        first = [ids[2], *ids[70:], ids[0], ids[1], *ids[3:34]]
        with patch.object(search, "_embedding_text", side_effect=lambda db, r: r["id"]):
            self.assertEqual(set(self.scores(scope, seeds)), set(first))
            self.assertEqual(
                self.provider.batches, [first[i : i + 16] for i in range(0, 64, 16)]
            )
            self.db.execute("DELETE FROM retrieval_vectors WHERE id='app0000'")
            self.assertEqual(set(self.scores(scope)), set(ids))
            self.assertEqual(self.provider.batches[4], [ids[0], *ids[34:49]])
            self.assertEqual(self.provider.batches[-1], ids[65:70])

    def test_read_only_snapshot_uses_only_available_scoped_vectors(self):
        self.add("other", 100)
        self.add("app", 2)
        self.warm()
        self.db.execute("DELETE FROM retrieval_vectors WHERE id='app0001'")
        self.db.commit()
        snapshot = sqlite3.connect(":memory:", factory=index.PublishedIndex)
        self.addCleanup(snapshot.close)
        self.db.backup(snapshot)
        snapshot.row_factory = sqlite3.Row
        snapshot.execute("PRAGMA query_only=ON")
        scores = search._vector_scores(
            snapshot, self.provider, "query", ["app0001"], make_scope(repo="app"), 5
        )
        self.assertEqual(scores, {"app0000": 1.0})
        self.assertEqual(self.provider.batches, [])
