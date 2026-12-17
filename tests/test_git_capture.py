import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from grephopper import git_context
from tests.test_tracking_git import git


class GitCaptureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.base)))
        self.repo = self.base / "repo"
        git(self.base, "init", "-q", "-b", "trunk", str(self.repo))
        self.sub = self.repo / "dir with spaces"
        self.sub.mkdir()
        self.name = "strange\tname\n.py"
        self.file = self.sub / self.name
        self.file.write_text("first\n")
        (self.repo / "other.py").write_text("outside\n")
        (self.repo / ".gitignore").write_text("skip.py\n")

    def commit(self):
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "test")
        return git(self.repo, "rev-parse", "HEAD")

    def test_scoped_paths_unborn_deletion_and_ignored_files(self):
        (self.sub / "skip.py").write_text("ignored")
        snap = git_context.capture(str(self.sub))
        self.assertEqual(
            (snap.source, snap.branch, snap.head), ("worktree", "trunk", None)
        )
        self.assertEqual(snap.tracked, set())
        self.assertEqual(snap.paths, {self.name})
        self.assertIs(snap.dirty, True)
        head = self.commit()
        (self.repo / "other.py").write_text("changed outside\n")
        with patch.dict(os.environ, GIT_DIR="/missing", GIT_WORK_TREE="/missing"):
            snap = git_context.capture(str(self.sub))
        self.assertEqual(snap.head, head)
        self.assertIs(snap.dirty, False)
        self.assertEqual(
            snap.blobs, {self.name: git(self.sub, "hash-object", self.name)}
        )
        self.assertEqual(snap.paths, snap.tracked)
        self.assertEqual(snap, git_context.capture(str(self.sub)))
        self.file.unlink()
        self.assertTrue(git_context.capture(str(self.sub)).dirty)
        git(self.sub, "add", "-u", ".")
        deleted = git_context.capture(str(self.sub))
        self.assertTrue(deleted.dirty)
        self.assertEqual(deleted.paths, set())
        self.assertEqual(deleted.blobs, snap.blobs)

    def test_detached_and_separate_worktree(self):
        head = self.commit()
        other = self.base / "other"
        git(self.repo, "worktree", "add", "-q", "-b", "test", str(other))
        git(self.repo, "switch", "-q", "--detach")
        self.file.write_text("modified\n")
        detached = git_context.capture(str(self.repo))
        self.assertEqual(
            (detached.branch, detached.head, detached.dirty), (None, head, True)
        )
        second = git_context.capture(str(other))
        self.assertEqual(
            (second.branch, second.head, second.dirty), ("test", head, False)
        )
        self.assertEqual(detached.blobs, second.blobs)

    def test_status_does_not_run_external_filters_or_write_index(self):
        self.commit()
        git(self.repo, "config", "filter.custom.clean", "touch marker && cat")
        git(self.repo, "config", "filter.custom.required", "true")
        (self.repo / ".gitattributes").write_text("*.py filter=custom\n")
        (self.repo / "other.py").write_text("changed\n")
        index = self.repo / ".git/index"
        before = index.read_bytes()
        snap = git_context.capture(str(self.repo))
        self.assertTrue(snap.dirty)
        self.assertFalse((self.repo / "marker").exists())
        self.assertEqual(before, index.read_bytes())

    def test_literal_detached_branch_and_unrelated_status_headers(self):
        head = self.commit()
        git(self.repo, "update-ref", "refs/heads/(detached)", head)
        git(self.repo, "symbolic-ref", "HEAD", "refs/heads/(detached)")
        before = git_context.capture(str(self.repo))
        self.assertEqual(before.branch, "(detached)")
        self.file.write_text("stashed\n")
        git(self.repo, "stash", "push", "-q")
        git(self.repo, "config", "status.showStash", "true")
        self.assertEqual(before, git_context.capture(str(self.repo)))

    def test_directory_and_git_failure_are_distinct(self):
        directory = git_context.capture(str(self.base))
        self.assertEqual(directory.source, "directory")
        self.assertIsNone(directory.dirty)
        broken = self.base / "broken"
        (broken / ".git").mkdir(parents=True)
        self.assertEqual(git_context.capture(str(broken)).source, "unknown")
        with patch.object(
            git_context, "_git", side_effect=subprocess.TimeoutExpired("git", 1)
        ):
            unknown = git_context.capture(str(self.repo))
        self.assertEqual(unknown.source, "unknown")
        self.assertTrue(unknown.reason)
        self.assertIsNone(unknown.dirty)
