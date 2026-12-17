import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from grephopper import index, revision_index, search, workspace
from tests.test_tracking_git import git


def database_path(db):
    return Path(db.execute("PRAGMA database_list").fetchone()[2])


class RevisionIndexTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        git(self.repo, "init", "-qb", "main")
        for name in ("left", "right"):
            directory = self.repo / name
            directory.mkdir()
            (directory / "module.py").write_text(f"value = '{name}'\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "base")
        self.left = str(self.repo / "left")
        self.right = str(self.repo / "right")

    def test_one_private_read_only_snapshot_by_root_and_sha(self):
        git(self.repo, "branch", "release")
        with (
            patch.object(tempfile, "gettempdir", return_value=self.left),
            revision_index.Cache() as cache,
        ):
            with cache.snapshot(self.left, "release") as (db, sha):
                first = database_path(db)
                self.assertFalse(first.is_relative_to(self.repo))
                self.assertEqual(first.parent.stat().st_mode & 0o077, 0)
                self.assertIsInstance(db, index.RevisionIndex)
                self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute("DELETE FROM files")
            git(self.repo, "branch", "-d", "release")
            with patch.object(index, "sync", side_effect=AssertionError):
                with cache.snapshot(self.left, sha) as (db, pinned):
                    self.assertEqual(pinned, sha)
                    self.assertEqual(database_path(db), first)
                    self.assertEqual(
                        workspace.read(db, "module.py")["text"], "value = 'left'"
                    )
            with self.assertRaises(ValueError), cache.snapshot(self.left, "release"):
                self.fail("A deleted ref must not resolve through the cache")
            self.assertFalse(first.exists())
            with cache.snapshot(self.left, sha) as (db, _):
                first = database_path(db)
            with cache.snapshot(self.right, sha) as (db, _):
                second = database_path(db)
                self.assertEqual(
                    workspace.read(db, "module.py")["text"], "value = 'right'"
                )
            self.assertFalse(first.exists())
            self.assertTrue(second.is_file())
        self.assertFalse(second.parent.exists())

    def test_failed_build_is_discarded_and_retried(self):
        def fail(db):
            self.partial = database_path(db)
            raise ValueError("interrupted during indexing")

        with revision_index.Cache() as cache:
            with cache.snapshot(self.left, "main") as (_, old):
                pass
            (self.repo / "left/module.py").write_text("value = 42\n")
            git(self.repo, "commit", "-qam", "new")
            with (
                patch.object(search, "prepare_postings", side_effect=fail),
                self.assertRaises(ValueError),
                cache.snapshot(self.left, "main"),
            ):
                self.fail("Neither the previous nor the partial index is valid")
            self.assertFalse(self.partial.exists())
            with cache.snapshot(self.left, "main") as (db, sha):
                self.assertNotEqual(sha, old)
                self.assertEqual(workspace.read(db, "module.py")["text"], "value = 42")

    def test_oversized_snapshot_is_used_only_for_the_current_call(self):
        with (
            patch.object(revision_index, "MAX_CACHE_BYTES", 1),
            revision_index.Cache() as cache,
        ):
            with cache.snapshot(self.left, "main") as (db, _):
                path = database_path(db)
                self.assertGreater(path.stat().st_size, 1)
                self.assertEqual(
                    workspace.read(db, "module.py")["text"], "value = 'left'"
                )
            self.assertFalse(path.exists())

    def test_committed_bytes_and_local_notes_stay_separate(self):
        body = b"def attempts():\r\n    return 3\r\n"
        src = Path(self.left, "retry.py")
        src.write_bytes(body)
        Path(self.left, ".gitattributes").write_text("retry.py -text\n")
        Path(self.left, "invalid.py").write_bytes(b"bad\xff")
        Path(self.left, "nul.py").write_bytes(b"bad\0")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "bytes")
        src.write_text("def attempts():\n    return 7\n")
        live = workspace.connect(self.repo / "live.db")
        self.addCleanup(live.close)
        workspace.refresh(live, [self.left], graph="native")
        workspace.remember(
            live, "attempts", "local only", [{"path": "retry.py"}], verified=True
        )
        live.commit()
        before = list(live.iterdump())
        with (
            revision_index.Cache() as cache,
            cache.snapshot(self.left, "HEAD") as (db, _),
        ):
            read = workspace.read(db, "retry.py")
            self.assertEqual(read["digest"], hashlib.sha256(body).hexdigest())
            self.assertEqual(read["text"], "def attempts():\n    return 3")
            self.assertFalse(db.execute("SELECT 1 FROM notes").fetchone())
            self.assertEqual(
                {row[0] for row in db.execute("SELECT path FROM files")},
                {"retry.py", "module.py"},
            )
        self.assertEqual(before, list(live.iterdump()))
        self.assertIn("return 7", workspace.read(live, "retry.py")["text"])
