import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from grephopper import revisions, tracking_git
from tests.test_tracking_git import git


class RevisionSourceTests(unittest.TestCase):
    def test_scoped_bytes_stay_pinned_after_ref_moves(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(tmp).resolve()
        git(root, "init", "-qb", "main")
        sub = root / "src"
        sub.mkdir()
        (root / "outside.go").write_text("package outside\n")
        path = sub / "retry.go"
        for attempts in (3, 5):
            path.write_bytes(
                f"package retry\r\nconst maxAttempts = {attempts}\r\n".encode()
            )
            git(root, "add", ".")
            git(root, "commit", "-qm", str(attempts))
            if attempts == 3:
                git(root, "branch", "release")
        old = git(root, "rev-parse", "release")
        new = git(root, "rev-parse", "HEAD")
        path.write_text("local edits\n")
        # A replace ref must not change the bytes behind a reported SHA.
        git(root, "replace", old, new)
        with patch.dict(os.environ, GIT_DIR="/missing", GIT_WORK_TREE="/missing"):
            selected = revisions.select_root([str(sub)])
            sha = revisions.resolve(selected, "release")
            git(root, "branch", "-f", "release", new)
            blobs = {
                name: read()
                for name, _, read in tracking_git.local_blobs(Path(selected), sha)
            }
            self.assertEqual(sha, old)
            self.assertEqual(revisions.resolve(selected, "release"), new)
        self.assertEqual(
            blobs, {"retry.go": b"package retry\r\nconst maxAttempts = 3\r\n"}
        )
        self.assertEqual(path.read_text(), "local edits\n")
