import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from grephopper import git_context
from grephopper.revisions import resolve, select_root
from tests.test_tracking_git import git


class RevisionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.base)))
        self.repo = str(self.base / "working directory")
        git(self.base, "init", "-q", "-b", "main", self.repo)
        self.commit = self.new_commit(self.repo)

    def new_commit(self, root):
        git(root, "commit", "-qm", "test", "--allow-empty")
        return git(root, "rev-parse", "HEAD")

    def test_select_one_configured_root_before_git(self):
        roots = [self.repo, str(self.base)]
        with patch.object(git_context, "_git", side_effect=AssertionError):
            self.assertEqual(select_root([self.repo]), self.repo)
            self.assertEqual(select_root(roots, repo=self.repo), self.repo)
            self.assertEqual(select_root(roots, repos=[self.repo]), self.repo)
            for args in (
                {},
                {"repo": self.repo, "repos": [self.repo]},
                {"repos": []},
                {"repos": roots},
                {"repos": [self.repo] * 2},
                {"repo": self.repo + "/.."},
                {"repo": self.repo + "/.git"},
            ):
                with self.subTest(args=args), self.assertRaises(ValueError):
                    select_root(roots, **args)
            Path(self.repo).rename(self.base / "old")
            Path(self.repo).symlink_to(self.base)
            with self.assertRaises(ValueError):
                select_root([self.repo])

    def test_local_remote_tag_and_detached_head(self):
        git(self.repo, "tag", "release", self.commit)
        git(self.repo, "update-ref", "refs/remotes/origin/other", self.commit)
        git(self.repo, "switch", "-qc", "feature/один")
        new = self.new_commit(self.repo)
        git(self.repo, "switch", "-q", "--detach")
        git(self.repo, "update-ref", "refs/tags/HEAD", self.commit)
        with patch.dict(os.environ, GIT_DIR="/missing", GIT_WORK_TREE="/missing"):
            for name in (
                "main",
                "refs/heads/main",
                "release",
                "refs/tags/HEAD",
                "origin/other",
                "refs/remotes/origin/other",
                self.commit.upper(),
            ):
                with self.subTest(name=name):
                    self.assertEqual(resolve(self.repo, name), self.commit)
            for name in ("HEAD", "feature/один", new):
                self.assertEqual(resolve(self.repo, name), new)
            with self.assertRaises(ValueError):
                resolve(self.repo, "other")

    def test_ambiguous_names_and_annotated_tag(self):
        tag_target = self.new_commit(self.repo)
        git(self.repo, "tag", "-a", "main", "-m", "release", self.commit)
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            resolve(self.repo, "main")
        self.assertEqual(resolve(self.repo, "refs/heads/main"), tag_target)
        self.assertEqual(resolve(self.repo, "refs/tags/main"), self.commit)
        tag_oid = git(self.repo, "rev-parse", "refs/tags/main")
        with self.assertRaises(ValueError):
            resolve(self.repo, tag_oid)
        for ref in ("refs/remotes/origin/dev", "refs/heads/origin/dev"):
            git(self.repo, "update-ref", ref, self.commit)
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            resolve(self.repo, "origin/dev")

    def test_pin_oid_before_ref_moves_and_use_full_sha_after_deletion(self):
        git(self.repo, "branch", "release", self.commit)
        new = self.new_commit(self.repo)
        real_git = git_context._git

        def move_after_lookup(root, *args):
            output = real_git(root, *args)
            if args[0] == "show-ref":
                git(root, "update-ref", "refs/heads/release", new)
            return output

        with patch.object(git_context, "_git", side_effect=move_after_lookup):
            self.assertEqual(resolve(self.repo, "release"), self.commit)
        self.assertEqual(resolve(self.repo, "release"), new)
        git(self.repo, "branch", "-qD", "release")
        with self.assertRaises(ValueError):
            resolve(self.repo, "release")
        self.assertEqual(resolve(self.repo, self.commit), self.commit)

    def test_no_expressions_abbreviations_or_hidden_refs(self):
        self.new_commit(self.repo)
        tree = git(self.repo, "rev-parse", "HEAD^{tree}")
        git(self.repo, "tag", "tree-only", tree)
        git(self.repo, "update-ref", "refs/custom/hidden", self.commit)
        git(self.repo, "update-ref", "refs/heads/sub/refs/heads/short", self.commit)
        for value in (
            "",
            "x" * 257,
            "--help",
            "main\0",
            "HEAD^",
            "HEAD~1",
            "HEAD^{commit}",
            "main@{0}",
            "HEAD:",
            "HEAD..main",
            "refs/custom/hidden",
            "refs/heads/*",
            "short",
            self.commit[:12],
            "f" * 40,
            "a" * 64,
            tree,
            "tree-only",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                resolve(self.repo, value)

    def test_git_errors_are_safe(self):
        empty = str(self.base / "unborn")
        git(self.base, "init", "-q", "-b", "main", empty)
        for root in (empty, str(self.base), self.repo + "/.git"):
            with self.subTest(root=root), self.assertRaises(ValueError):
                resolve(root, "HEAD")
        for failure in (
            subprocess.TimeoutExpired("secret", 1),
            subprocess.CalledProcessError(1, "secret", stderr=b"secret"),
            OSError("secret"),
        ):
            with patch.object(git_context, "_git", side_effect=failure):
                with self.assertRaises(ValueError) as error:
                    resolve(self.repo, "HEAD")
                self.assertNotIn("secret", str(error.exception))

    def test_sha256_does_not_accept_sha1_length_prefix(self):
        root = str(self.base / "sha256")
        git(self.base, "init", "-q", "--object-format=sha256", "-b", "main", root)
        sha = self.new_commit(root)
        self.assertEqual(len(sha), 64)
        self.assertEqual(resolve(root, "main"), sha)
        self.assertEqual(resolve(root, sha), sha)
        with self.assertRaises(ValueError):
            resolve(root, sha[:40])
