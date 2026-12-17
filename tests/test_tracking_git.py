import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from grephopper import index
from grephopper import tracking_git as remote


def git(directory, *args):
    return (
        subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgSign=false",
                "-c",
                "core.hooksPath=/dev/null",
                *args,
            ],
            cwd=directory,
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        )
        .decode()
        .strip()
    )


class TrackingGitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.server = base / "remote with spaces.git"
        self.dev = base / "developer"
        self.store = base / "private" / "repo.git"
        git(base, "init", "--bare", "-q", "-b", "trunk", str(self.server))
        git(base, "init", "-q", "-b", "trunk", str(self.dev))
        git(self.dev, "remote", "add", "origin", str(self.server))

    def test_source_and_clone_configuration(self):
        for value in (
            "git@gitlab.example.com:team/backend.git",
            "ssh://git@gitlab.example.com:2222/a/b/c.git",
            "https://gitlab.example.com:8443/group/other.git",
        ):
            self.assertEqual(value, remote.resolve(value))
        git(self.dev, "remote", "add", "team", "../remote with spaces.git")
        git(self.dev, "remote", "set-url", "--add", "team", "git@host:second.git")
        git(self.dev, "remote", "add", "bad", "https://user:secret@host/a/repo")
        before = (self.dev / ".git/config").read_bytes()
        self.assertEqual(str(self.server), remote.resolve(str(self.dev)))
        self.assertEqual(str(self.server), remote.resolve(str(self.dev), "team"))
        self.assertEqual(str(self.server), remote.resolve(self.server.as_uri()))
        for name in ("bad", "--upload-pack", "../repo", "missing", ""):
            with self.assertRaises(ValueError) as error:
                remote.resolve(str(self.dev), name)
            self.assertNotIn("secret", str(error.exception))
        self.assertEqual(before, (self.dev / ".git/config").read_bytes())

    def test_invalid_inputs_are_not_echoed(self):
        for value in (
            "https://secret@host/repo",
            "https://host/repo?token=secret",
            "ssh://git:secret@host/repo",
            "git@-host:repo.git",
            "ext::secret",
            "-u=secret",
            "https://host/../repo",
            "git@host:repo\nsecret",
            "ssh://host:99999/repo",
            "git@host:repo;secret",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError) as error:
                remote.resolve(value)
            self.assertNotIn("secret", str(error.exception))

    def test_exact_blob_identity_no_attributes_hooks_symlinks_or_private_paths(self):
        body = b"def value(): return '$Format:%H$'\n"
        (self.dev / "source.py").write_bytes(body)
        (self.dev / "ignore.py").write_text("print(1)\n")
        (self.dev / "secret.py").write_text("private\n")
        (self.dev / ".gitattributes").write_text(
            "source.py export-subst\nignore.py export-ignore\n"
        )
        (self.dev / "link.py").symlink_to("source.py")
        (self.dev / "big.py").write_bytes(b"x" * (index.MAX_BYTES + 1))
        (self.dev / "vendor").mkdir()
        (self.dev / "vendor" / "skip.py").write_text("print(1)\n")
        git(self.dev, "add", "-f", ".")
        git(self.dev, "commit", "-qm", "base")
        sha = git(self.dev, "rev-parse", "HEAD")
        git(
            self.dev,
            "push",
            "-q",
            "origin",
            "trunk",
            "HEAD:refs/heads/feature/one",
            "HEAD:refs/tags/release",
            "HEAD:refs/merge-requests/1/head",
        )
        self.store.mkdir(parents=True)
        git(self.store, "init", "--bare", "-q")
        hook = self.store / "hooks/reference-transaction"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o700)
        url = remote.resolve(str(self.dev))
        expected = ("trunk", {"trunk": sha, "feature/one": sha})
        self.assertEqual(expected, remote.fetch(self.store, url))
        self.assertEqual(expected, remote.fetch(self.store, url))
        refs = git(self.store, "for-each-ref", "--format=%(refname)")
        self.assertEqual(refs, f"refs/grephopper/{sha}")
        values = {rel: read() for rel, _, read in remote.blobs(self.store, sha)}
        self.assertEqual(values, {"source.py": body, "ignore.py": b"print(1)\n"})
        with patch.object(remote, "_read_blob", side_effect=AssertionError):
            self.assertEqual(len(list(remote.blobs(self.store, sha))), 2)
        with self.assertRaises(ValueError):
            list(remote.blobs(self.store, "--help"))

    def test_empty_remote_changes_and_pruning(self):
        url = remote.resolve(str(self.server))
        self.assertEqual(remote.fetch(self.store, url)[1], {})
        git(self.dev, "commit", "-qm", "first", "--allow-empty")
        git(self.dev, "push", "-q", "origin", "trunk")
        old = remote.fetch(self.store, url)[1]["trunk"]
        git(self.dev, "commit", "-qm", "second", "--allow-empty")
        git(self.dev, "push", "-q", "origin", "trunk")
        new = remote.fetch(self.store, url)[1]["trunk"]
        self.assertNotEqual(old, new)
        self.assertEqual(git(self.store, "for-each-ref", "--format=%(objectname)"), new)
        self.server.rename(self.server.with_name("offline"))
        with self.assertRaisesRegex(ValueError, "ls-remote"):
            remote.fetch(self.store, url)
        self.assertEqual(git(self.store, "for-each-ref", "--format=%(objectname)"), new)

    def test_out_filter_uses_snapshot_root_for_local_and_published_blobs(self):
        nested = "module/out/runtime.yaml"
        body = b"mode: test\n"
        for name in ("OUT/tracked.yaml", nested):
            path = self.dev / name
            path.parent.mkdir(parents=True)
            path.write_bytes(body)
        (self.dev / ".gitignore").write_text("module/out/\n")
        git(self.dev, "add", "-f", ".")
        git(self.dev, "commit", "-qm", "base")
        sha = git(self.dev, "rev-parse", "HEAD")
        git(self.dev, "push", "-q", "origin", "trunk")
        for blobs in (
            remote.local_blobs(self.dev, sha),
            remote.blobs(self.server, sha),
        ):
            self.assertEqual({name: read() for name, _, read in blobs}, {nested: body})
        self.assertEqual(list(remote.local_blobs(self.dev / "module", sha)), [])

    def test_local_blobs_are_relative_to_root_and_pinned_to_the_commit(self):
        root = self.dev / "selected [1]"
        root.mkdir()
        path = root / "script.py"
        body = b"print('selected')\r\n"
        path.write_bytes(body)
        path.chmod(0o755)
        (self.dev / "script.py").write_text("outside\n")
        (root / "link.py").symlink_to("../script.py")
        (root / "credentials.py").write_text("ignored\n")
        (root / "empty.py").touch()
        (root / "big.py").write_bytes(b"x" * (index.MAX_BYTES + 1))
        (root / ".gitattributes").write_text("script.py -text\n")
        git(self.dev, "add", "-f", ".")
        git(self.dev, "commit", "-qm", "base")
        base = git(self.dev, "rev-parse", "HEAD")
        git(root, "update-index", "--add", "--cacheinfo", f"160000,{base},gitlink.py")
        git(self.dev, "commit", "-qm", "selected")
        sha = git(self.dev, "rev-parse", "HEAD")
        blob = git(root, "rev-parse", "HEAD:./script.py")
        other = git(root, "rev-parse", "HEAD:script.py")
        path.write_text("changed\n")
        git(self.dev, "commit", "-qam", "moved")
        git(self.dev, "replace", blob, other)
        with patch.dict(os.environ, GIT_DIR=str(self.server)):
            found = [
                (rel, oid, read()) for rel, oid, read in remote.local_blobs(root, sha)
            ]
        self.assertEqual(found, [("script.py", blob, body)])
        with patch.object(remote, "_read_blob", side_effect=AssertionError):
            self.assertEqual(len(list(remote.local_blobs(root, sha))), 1)
        with self.assertRaises(ValueError):
            list(remote.local_blobs(root, "--help"))

    def test_local_missing_object_fails_offline_with_safe_diagnostic(self):
        (self.dev / "script.py").write_text("print(1)\n")
        git(self.dev, "add", "script.py")
        git(self.dev, "commit", "-qm", "base")
        sha = git(self.dev, "rev-parse", "HEAD")
        oid = git(self.dev, "rev-parse", "HEAD:script.py")
        obj = self.dev / ".git" / "objects" / oid[:2] / oid[2:]
        obj.rename(self.dev / "moved")
        with (
            patch.dict(os.environ, GIT_ALLOW_PROTOCOL="file", GIT_NO_LAZY_FETCH="0"),
            patch.object(subprocess, "Popen", wraps=subprocess.Popen) as start,
            self.assertRaisesRegex(remote.GitError, "unavailable|ls-tree"),
        ):
            list(remote.local_blobs(self.dev, sha))
        for call in start.call_args_list:
            env = call.kwargs["env"]
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "")
            self.assertEqual(env["GIT_NO_LAZY_FETCH"], "1")
        with remote._process(self.dev, "cat-file", "--batch") as child:
            with self.assertRaisesRegex(remote.GitError, "unavailable"):
                remote._read_blob(child, oid, 9)

    def test_case_distinct_names_and_incomplete_lists(self):
        a, b = "a" * 40, "b" * 40
        raw = f"{a}\trefs/heads/A\n{b}\trefs/heads/a\n".encode()
        self.assertEqual(remote._heads(raw), (None, {"A": a, "a": b}))
        head = f"ref: refs/heads/trunk\tHEAD\n{a}\tHEAD\n".encode()
        for broken in (raw[:-1], raw + raw, b"wrong\trefs/heads/a\n", b"bad\n", head):
            with self.assertRaises(ValueError):
                remote._heads(broken)

    def test_git_timeout_omits_command_and_credentials(self):
        error = subprocess.TimeoutExpired(["git", "https://secret@host/repo"], 60)
        with patch.object(subprocess.Popen, "communicate", side_effect=error):
            with self.assertRaises(ValueError) as raised:
                remote._git(self.dev, "ls-remote", "--help")
        self.assertEqual(str(raised.exception), "Git ls-remote timed out")
