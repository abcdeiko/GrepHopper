import sqlite3
import unittest

from grephopper import search
from grephopper.scope import make_scope


class LexicalScope(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        for statement in search._SCHEMA:
            self.db.execute(statement)

    def add(self, uid, repo, path, *terms):
        self.db.execute(
            "INSERT INTO retrieval_docs VALUES (?, ?, ?, '', '', '', 1, 1, '', '')",
            (uid, repo, path),
        )
        self.db.executemany(
            "INSERT INTO retrieval_terms VALUES (?, ?, 1)",
            ((term, uid) for term in terms),
        )

    def test_scoped_counts_and_ranks_match_an_isolated_index(self):
        self.add("a", "app", "src/a.py", "open", "order")
        self.add("b", "app", "src/b.py", "open")
        self.add("c", "app", "src/c.py", "open")
        terms = {"open": 1.0, "order": 0.5}
        expected = search._lexical(self.db, terms, None, 3)
        self.add("d", "other", "src/d.py", "order")
        self.add("e", "app", "tests/e.py", "order")
        self.add("f", "app", "src/f.js", "order")
        scope = make_scope(repo="app", path_glob="src/*.py")
        for pool in (2, 3):
            scores, matches = search._lexical(self.db, terms, scope, pool)
            self.assertEqual(list(scores.items()), list(expected[0].items())[:pool])
            self.assertEqual(matches, {uid: expected[1][uid] for uid in scores})
        empty = make_scope(repos=[])
        self.assertEqual(search._lexical(self.db, terms, empty, 3), ({}, {}))

    def test_more_missing_terms_do_not_multiply_work_by_the_repo_size(self):
        for i in range(512):
            self.add(str(i), "app", "src.py", "common")
        self.add("target", "app", "target.py", "needle")
        scope = make_scope(repo="app")

        def work(extra):
            terms = {"needle": 1.0, **dict.fromkeys(map(str, range(extra)), 0.5)}
            # Compare SQLite VM instructions, independent of host speed.
            ticks = 0

            def tick():
                nonlocal ticks
                ticks += 1

            self.db.set_progress_handler(tick, 100)
            try:
                scores, _ = search._lexical(self.db, terms, scope, 40)
            finally:
                self.db.set_progress_handler(None, 0)
            self.assertEqual(list(scores), ["target"])
            return ticks

        self.assertLess(work(32), 5 * work(0))
