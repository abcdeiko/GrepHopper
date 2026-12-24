import sqlite3
import unittest
from unittest.mock import patch

from grephopper import index, search

INDEXES = {
    "retrieval_docs_path",
    "retrieval_terms_id",
    "retrieval_name",
    "retrieval_vector_symbol",
}


class PostingsBuild(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        index.init(self.db)
        self.db.executescript("""
            BEGIN;
            INSERT INTO files VALUES ('r','a.py','1','return cobalt'),
                                     ('r','b.py','2','return saffron');
            INSERT INTO symbols VALUES ('a','r','a.py','alpha','function',1,1,''),
                                       ('b','r','b.py','beta','function',1,1,'');
        """)

    def indexes(self):
        rows = self.db.execute("SELECT name FROM sqlite_master WHERE type='index'")
        return INDEXES.intersection(name for (name,) in rows)

    def terms(self, symbol):
        rows = self.db.execute("SELECT term FROM retrieval_terms WHERE id=?", (symbol,))
        return {term for (term,) in rows}

    def test_prepare_search_restores_cache_after_interruption_and_success(self):
        prepare = search.prepare_postings
        observed = []

        def cache_size():
            return self.db.execute("PRAGMA cache_size").fetchone()[0]

        def interrupt_once(db):
            observed.append(cache_size())
            if len(observed) == 1:
                raise InterruptedError
            prepare(db)

        for size, active in ((-2000, -8192), (256, 256)):
            with (
                self.subTest(cache_size=size),
                patch.object(search, "prepare_postings", interrupt_once),
            ):
                observed.clear()
                self.db.execute(f"PRAGMA cache_size={size}")
                with self.assertRaises(InterruptedError):
                    search.prepare_search(self.db)
                self.assertEqual(cache_size(), size)
                search.prepare_search(self.db)
                self.assertEqual(cache_size(), size)
                self.assertEqual(observed, [active, active])

    def test_interrupted_first_build_rolls_back_and_retry_creates_indexes(self):
        index_file = search._index_file

        def interrupt(*args, **kwargs):
            index_file(*args, **kwargs)
            self.assertFalse(self.indexes())
            raise RuntimeError("interrupted")

        with patch.object(search, "_index_file", interrupt):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                search.prepare_postings(self.db)

        self.assertTrue(self.db.in_transaction)
        self.assertIsNone(
            self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='retrieval_docs'"
            ).fetchone()
        )
        search.prepare_postings(self.db)
        self.assertEqual(self.indexes(), INDEXES)
        self.assertIn("cobalt", self.terms("a"))
        self.assertIn("saffron", self.terms("b"))

    def test_incremental_update_restores_missing_index_before_deleting_terms(self):
        search.prepare_postings(self.db)
        self.db.executescript("""
            DROP INDEX retrieval_terms_id;
            CREATE TRIGGER check_terms_index BEFORE DELETE ON retrieval_terms BEGIN
                SELECT RAISE(ABORT, 'untouched file') WHERE OLD.id='b';
                SELECT 1 FROM retrieval_terms INDEXED BY retrieval_terms_id WHERE id=OLD.id;
            END;
            UPDATE files SET body='return indigo', digest='3' WHERE path='a.py';
        """)
        search.prepare_postings(self.db)
        self.assertNotIn("cobalt", self.terms("a"))
        self.assertIn("indigo", self.terms("a"))

    def test_schema_rebuild_repairs_postings_and_tracks_subsequent_deletion(self):
        search.prepare_postings(self.db)
        self.db.executescript("""
            UPDATE retrieval_meta SET value='legacy' WHERE key='schema';
            DROP INDEX retrieval_docs_path;
            DELETE FROM retrieval_terms;
        """)
        search.prepare_postings(self.db)
        self.assertEqual(self.indexes(), INDEXES)
        self.assertIn("cobalt", self.terms("a"))

        self.db.execute("DELETE FROM symbols WHERE id='a'")
        search.prepare_postings(self.db)
        self.assertEqual(
            dict(self.db.execute("SELECT id,name FROM retrieval_docs")), {"b": "beta"}
        )
        self.assertFalse(self.terms("a"))
        self.assertIn("saffron", self.terms("b"))

    def test_edit_preserves_unchanged_terms_and_matches_a_fresh_build(self):
        search.prepare_postings(self.db)
        self.db.executescript("""
            INSERT INTO retrieval_vectors VALUES ('p','a',x'01'),('p','b',x'02');
            CREATE TRIGGER keep_terms BEFORE DELETE ON retrieval_terms
            WHEN OLD.id='a' AND OLD.term IN ('alpha', 'cobalt') BEGIN
                SELECT RAISE(ABORT, 'surviving term removed');
            END;
            CREATE TRIGGER keep_weights BEFORE UPDATE ON retrieval_terms
            WHEN OLD.weight=NEW.weight BEGIN
                SELECT RAISE(ABORT, 'unchanged weight rewritten');
            END;
            UPDATE files SET body='return cobalt cobalt indigo',digest='3' WHERE path='a.py';
        """)

        def postings():
            return [
                tuple(row)
                for row in self.db.execute(
                    "SELECT id,term,weight FROM retrieval_terms ORDER BY id,term"
                )
            ]

        old = postings()
        search.prepare_postings(self.db)
        edited = postings()
        self.assertNotEqual(old, edited)
        self.assertIn("indigo", self.terms("a"))
        self.assertEqual(
            [r[0] for r in self.db.execute("SELECT id FROM retrieval_vectors")], ["b"]
        )
        self.db.executescript("""
            DROP TRIGGER keep_terms;
            DROP TRIGGER keep_weights;
            UPDATE retrieval_meta SET value='legacy' WHERE key='schema';
        """)
        search.prepare_postings(self.db)
        self.assertEqual(edited, postings())

    def test_interrupted_edit_restores_existing_terms_and_pending_work(self):
        search.prepare_postings(self.db)
        old = self.terms("a")
        self.db.executescript("""
            UPDATE files SET body='return indigo',digest='3' WHERE path='a.py';
            CREATE TRIGGER interrupt_term BEFORE INSERT ON retrieval_terms
            WHEN NEW.term='indigo' BEGIN
                SELECT RAISE(ABORT, 'interrupted');
            END;
        """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupted"):
            search.prepare_postings(self.db)
        self.assertEqual(self.terms("a"), old)
        self.assertEqual(
            self.db.execute("SELECT path FROM retrieval_pending").fetchone()[0], "a.py"
        )
        self.db.execute("DROP TRIGGER interrupt_term")
        search.prepare_postings(self.db)
        self.assertIn("indigo", self.terms("a"))
        self.assertNotIn("cobalt", self.terms("a"))

    def test_disappearing_file_and_empty_weights_leave_no_stale_terms(self):
        search.prepare_postings(self.db)
        self.db.execute("DELETE FROM files WHERE path='a.py'")
        self.db.execute("UPDATE files SET body='' WHERE path='b.py'")
        with patch.object(search, "_field_weights", return_value={}):
            search.prepare_postings(self.db)
        self.assertFalse(self.terms("a"))
        self.assertFalse(self.terms("b"))
        self.assertEqual(
            dict(self.db.execute("SELECT id,name FROM retrieval_docs")), {"b": "beta"}
        )
