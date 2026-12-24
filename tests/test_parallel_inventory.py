import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier, Event, Lock, get_ident
from unittest.mock import patch

from grephopper import git_context, index, provenance, workspace
from tests.test_tracking_git import git


class ParallelInventoryTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(base)))
        self.path = base / "index.sqlite"
        self.db = self.enterContext(closing(workspace.connect(self.path)))
        self.roots = [str(base / name) for name in ("a", "b")]
        for root in self.roots:
            git(base, "init", "-q", "-b", "main", root)
            (Path(root) / "same.py").write_text("value = 1\n")

    def sync(self):
        return index.sync(self.db, self.roots, graph="native")

    def test_single_root_captures_inline(self):
        callers = []

        def capture(root):
            callers.append(get_ident())
            return git_context.Snapshot("worktree")

        with patch.object(git_context, "capture", capture):
            index.sync(self.db, self.roots[:1], graph="native")
        self.assertEqual(callers, [get_ident(), get_ident()])

    def test_both_passes_overlap_four_captures_and_preserve_order(self):
        roots = [str(self.path.parent / name) for name in ("z", "a", "c", "b", "d")]
        calls = dict.fromkeys(roots, 0)
        workers = [set(), set()]
        lock = Lock()
        barrier = Barrier(4, timeout=5)
        last_done = [Event(), Event()]

        def capture(root):
            with lock:
                turn = calls[root]
                calls[root] += 1
                workers[turn].add(get_ident())
            if root == roots[-1]:
                last_done[turn].set()
            else:
                barrier.wait()
                if root == roots[0]:
                    self.assertTrue(last_done[turn].wait(5))
            return git_context.Snapshot("worktree", branch=root)

        with patch.object(git_context, "capture", capture):
            _, snapshots = index._local_inventory(self.db, roots)
        self.assertEqual(list(snapshots), roots)
        self.assertEqual([snap.branch for snap in snapshots.values()], roots)
        self.assertEqual(calls, dict.fromkeys(roots, 2))
        self.assertEqual([len(group) for group in workers], [4, 4])

    def test_branch_switches_retry_both_roots_with_their_own_provenance(self):
        capture = git_context.capture
        calls = dict.fromkeys(self.roots, 0)
        switch = Barrier(2, timeout=5)

        def change_branch(root):
            calls[root] += 1
            if calls[root] == 2:
                switch.wait()
                git(root, "switch", "-qc", Path(root).name)
            return capture(root)

        with patch.object(git_context, "capture", change_branch):
            stats = self.sync()
        self.assertEqual(stats["changed"], 2)
        self.assertEqual(calls, dict.fromkeys(self.roots, 4))
        for root in self.roots:
            info = provenance.lookup(self.db, root, "same.py")
            self.assertEqual(info["branch"], Path(root).name)
            self.assertEqual(info["file_state"], "untracked")

    def change_after_fast_capture(self, change):
        slow, fast = self.roots
        observed = Event()
        calls = dict.fromkeys(self.roots, 0)
        capture = git_context.capture

        def finish(root):
            calls[root] += 1
            if root == slow and calls[root] == 2:
                self.assertTrue(observed.wait(5))
                change()
            snapshot = capture(root)
            if root == fast and calls[root] == 2:
                observed.set()
            return snapshot

        with patch.object(git_context, "capture", finish):
            self.sync()
        self.assertEqual(calls, dict.fromkeys(self.roots, 4))

    def test_edit_after_one_status_finishes_before_the_other_rechecks_stamps(self):
        fast = self.roots[1]
        path = Path(fast, "same.py")
        # The same untracked file and byte count in both snapshots.
        self.change_after_fast_capture(lambda: path.write_text("value = 2\n"))
        self.assertEqual(workspace.read(self.db, "same.py", fast)["text"], "value = 2")

    def test_late_branch_switch_that_only_adds_a_file(self):
        fast = self.roots[1]
        git(fast, "add", "same.py")
        git(fast, "commit", "-qm", "base")
        git(fast, "switch", "-qc", "other")
        Path(fast, "new.py").write_text("new = 2\n")
        git(fast, "add", "new.py")
        git(fast, "commit", "-qm", "add new file")
        git(fast, "switch", "-q", "main")
        self.change_after_fast_capture(lambda: git(fast, "switch", "-q", "other"))
        self.assertEqual(workspace.read(self.db, "new.py", fast)["text"], "new = 2")
        info = provenance.lookup(self.db, fast, "new.py")
        self.assertEqual(info["branch"], "other")
        self.assertEqual(info["head"], git(fast, "rev-parse", "HEAD"))
        self.assertEqual(info["file_state"], "matches_head")

    def test_late_switch_to_same_commit_in_linked_worktree_subdirectory(self):
        repo = Path(self.roots[1])
        (repo / "src").mkdir()
        (repo / "same.py").rename(repo / "src/same.py")
        git(repo, "add", "src")
        git(repo, "commit", "-qm", "base")
        git(repo, "branch", "other")
        linked = repo.parent / "linked checkout"
        git(repo, "worktree", "add", "-q", "-b", "feature", str(linked))
        fast = self.roots[1] = str(linked / "src")
        self.change_after_fast_capture(lambda: git(linked, "switch", "-q", "other"))
        info = provenance.lookup(self.db, fast, "same.py")
        self.assertEqual(info["branch"], "other")
        self.assertEqual(info["head"], git(repo, "rev-parse", "HEAD"))
        self.assertEqual(info["file_state"], "matches_head")

    def test_late_staging_in_subdirectory_preserves_bytes_but_changes_provenance(self):
        repo = Path(self.roots[1])
        (repo / "src").mkdir()
        (repo / "same.py").rename(repo / "src/same.py")
        fast = self.roots[1] = str(repo / "src")
        self.change_after_fast_capture(lambda: git(fast, "add", "same.py"))
        info = provenance.lookup(self.db, fast, "same.py")
        self.assertEqual(info["file_state"], "added")

    def test_late_soft_reset_changes_the_commit_without_switching_branches(self):
        fast = self.roots[1]
        git(fast, "config", "core.logAllRefUpdates", "true")
        git(fast, "add", "same.py")
        git(fast, "commit", "-qm", "base")
        base = git(fast, "rev-parse", "HEAD")
        git(fast, "commit", "--allow-empty", "-qm", "same files")
        self.change_after_fast_capture(lambda: git(fast, "reset", "--soft", "HEAD^"))
        self.assertEqual(provenance.lookup(self.db, fast, "same.py")["head"], base)

    def test_unavailable_optional_markers_preserve_successful_captures(self):
        plain, repo = self.roots
        git(repo, "add", "same.py")
        git(repo, "commit", "-qm", "base")
        linked = self.roots[1] = str(self.path.parent / "linked")
        git(repo, "worktree", "add", "-q", "-b", "feature", linked)
        run_git, lstat = git_context._git, Path.lstat
        checks = 0

        def timeout(root, *args):
            if args[0] == "rev-parse":
                self.assertEqual(root, linked)
                raise subprocess.TimeoutExpired("git", 90)
            return run_git(root, *args)

        def denied(path):
            nonlocal checks
            if path == Path(plain, ".git/HEAD"):
                checks += 1
                if checks == 2:
                    raise PermissionError
            return lstat(path)

        with (
            patch.object(git_context, "_git", timeout),
            patch.object(Path, "lstat", denied),
        ):
            self.assertEqual(self.sync()["files"], 2)
        self.assertEqual(checks, 2)
        self.assertEqual(provenance.lookup(self.db, plain)["branch"], "main")
        self.assertEqual(provenance.lookup(self.db, linked)["branch"], "feature")

    def change_both(self):
        self.sync()
        for root in self.roots:
            (Path(root) / "same.py").write_text("value = 222\n")

    def check_rollback_and_retry(self):
        for root in self.roots:
            self.assertEqual(
                workspace.read(self.db, "same.py", root)["text"], "value = 1"
            )
        self.assertEqual(self.sync()["changed"], 2)

    def test_repeated_edits_with_unchanged_status_roll_back_both_roots(self):
        self.change_both()

        def edit(path):
            data = path.read_bytes()
            if path.parent == Path(self.roots[1]):
                path.write_bytes(data + b"\n")
            return data

        with (
            patch.object(index, "_read_file", edit),
            self.assertRaisesRegex(ValueError, "changed during indexing"),
        ):
            self.sync()
        self.check_rollback_and_retry()

    def test_capture_exception_during_verification_rolls_back_both_roots(self):
        self.change_both()
        capture = git_context.capture
        calls = 0

        def fail_verification(root):
            nonlocal calls
            if root == self.roots[1]:
                calls += 1
                if calls == 2:
                    raise RuntimeError("capture failed")
            return capture(root)

        with (
            patch.object(git_context, "capture", fail_verification),
            self.assertRaisesRegex(RuntimeError, "capture failed"),
        ):
            self.sync()
        self.check_rollback_and_retry()

    def test_concurrent_clients_refresh_once_with_one_git_failure(self):
        start = Barrier(2, timeout=5)
        run_git = git_context._git

        def fail_one(root, *args):
            if root == self.roots[0]:
                raise OSError("unavailable")
            return run_git(root, *args)

        def refresh():
            with closing(workspace.connect(self.path)) as db:
                start.wait()
                with workspace.locked(self.path):
                    stats = workspace.refresh(db, self.roots, "native")
                    sources = [provenance.lookup(db, r)["source"] for r in self.roots]
                    self.assertEqual(sources, ["unknown", "worktree"])
                    self.assertEqual(stats["files"], 2)
                    return stats["changed"]

        with patch.object(git_context, "_git", fail_one), ThreadPoolExecutor(2) as pool:
            results = [pool.submit(refresh) for _ in range(2)]
            self.assertCountEqual([result.result() for result in results], [2, 0])
