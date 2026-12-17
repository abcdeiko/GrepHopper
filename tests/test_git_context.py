import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from grephopper import api, git_context, index, provenance, research, workspace
from tests.test_tracking_git import git


class GitContextTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.base)))
        self.repo = self.base / "repo"
        git(self.base, "init", "-q", "-b", "main", str(self.repo))
        self.file = self.repo / "retry.go"
        self.write(3)
        git(self.repo, "add", "retry.go")
        git(self.repo, "commit", "-qm", "base")
        self.db = self.connect()

    def connect(self):
        db = workspace.connect(self.base / "index.sqlite3")
        self.addCleanup(db.close)
        return db

    def write(self, attempts):
        self.file.write_text(f"package retry\nconst maxAttempts = {attempts}\n")

    def sync(self, *others):
        return index.sync(self.db, [self.repo, *others], graph="native")

    def info(self, path="retry.go", repo=None):
        ref = workspace.source(self.db, path, str(repo or self.repo))
        return provenance.lookup(self.db, **ref)

    def graph(self, name, query, *files):
        baseline = getattr(research, name)(self.db, query)
        expected = {}
        for repo, path in files:
            source = api.invoke(self.db, "read", dict(repo=repo, path=path))
            expected.setdefault(repo, {})[path] = source["provenance"]
        with (
            patch.object(provenance, "lookup", wraps=provenance.lookup) as lookup,
            patch.object(subprocess, "Popen", wraps=subprocess.Popen) as process,
        ):
            result = api.invoke(self.db, name, dict(query=query))
        process.assert_not_called()
        self.assertCountEqual([c.args[1:] for c in lookup.call_args_list], files)
        self.assertNotIn("provenance_by_file", baseline)
        self.assertEqual(result, dict(baseline, provenance_by_file=expected))
        return result

    def test_metadata_refresh_without_content_change(self):
        self.sync()
        git(self.repo, "switch", "-qc", "feature/retry-policy")
        self.write(5)
        git(self.repo, "commit", "-qam", "feature")
        feature = git(self.repo, "rev-parse", "HEAD")
        self.write(7)
        self.sync()
        self.assertEqual(self.info()["file_state"], "modified")
        self.assertEqual(self.info()["head"], feature)
        self.assertTrue(self.info()["dirty"])
        self.assertEqual(self.info()["branch"], "feature/retry-policy")
        self.assertIn("maxAttempts = 7", workspace.read(self.db, "retry.go")["text"])
        generation = "SELECT revision FROM fc_generation WHERE id=1"
        before = self.db.execute(generation).fetchone()[0]
        with patch.object(index, "_read_file", side_effect=AssertionError):
            git(self.repo, "switch", "-qc", "alias")
            self.assertEqual(self.sync()["changed"], 0)
            self.assertEqual(self.info()["branch"], "alias")
            self.assertEqual(self.info()["head"], feature)
            git(self.repo, "commit", "-qam", "commit seven")
            self.assertEqual(self.sync()["changed"], 0)
        self.assertEqual(self.info()["head"], git(self.repo, "rev-parse", "HEAD"))
        self.assertIs(self.info()["dirty"], False)
        self.assertEqual(self.info()["file_state"], "matches_head")
        self.assertEqual(self.db.execute(generation).fetchone()[0], before)

    def test_staged_bytes_differ_but_disk_matches_head(self):
        self.write(7)
        git(self.repo, "add", "retry.go")
        self.write(3)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "MM retry.go")
        self.sync()
        self.assertIs(self.info()["dirty"], True)
        self.assertEqual(self.info()["file_state"], "matches_head")
        (self.repo / "added.py").write_text("a = 1")
        (self.repo / "new.py").write_text("b = 2")
        git(self.repo, "add", "added.py")
        self.sync()
        self.assertEqual(self.info("added.py")["file_state"], "added")
        self.assertEqual(self.info("new.py")["file_state"], "untracked")

    def test_unrelated_change_outside_index_only_updates_dirty(self):
        self.sync()
        original = self.info()
        (self.repo / "other.bin").write_bytes(b"\0")
        with patch.object(provenance, "_blob_oid", side_effect=AssertionError):
            self.assertEqual(self.sync()["changed"], 0)
        self.assertEqual(self.info(), dict(original, dirty=True))

    def test_clean_git_status_does_not_imply_identical_bytes(self):
        (self.repo / ".gitattributes").write_text("retry.go text eol=crlf\n")
        self.file.write_bytes(b"package retry\r\nconst maxAttempts = 3\r\n")
        git(self.repo, "add", ".gitattributes", "retry.go")
        git(self.repo, "commit", "-qm", "use CRLF checkout")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.sync()
        self.assertIs(self.info()["dirty"], False)
        self.assertEqual(self.info()["file_state"], "modified")

    def test_same_path_and_digest_in_two_roots(self):
        other = self.base / "other"
        git(self.base, "init", "-q", "-b", "different", str(other))
        (other / "retry.go").write_bytes(self.file.read_bytes())
        self.sync(other)
        self.assertEqual(self.info()["branch"], "main")
        self.assertEqual(self.info()["file_state"], "matches_head")
        self.assertEqual(self.info(repo=other)["branch"], "different")
        self.assertEqual(self.info(repo=other)["file_state"], "untracked")

    def test_graph_distinguishes_candidates_with_identical_paths_and_bytes(self):
        other = self.base / "other"
        git(self.base, "init", "-q", "-b", "different", str(other))
        self.file.write_text("package retry\nfunc RetryInvoice() {}\n")
        (other / "retry.go").write_bytes(self.file.read_bytes())
        self.sync(other)
        files = ((str(self.repo), "retry.go"), (str(other), "retry.go"))
        self.graph("trace", "RetryInvoice", *files)
        ambiguous = self.graph("impact", "RetryInvoice", *files)
        self.assertTrue(ambiguous["ambiguous"])
        self.assertEqual(ambiguous["changed"], [])
        self.assertEqual(len(ambiguous["candidates"]), 2)
        candidate = ambiguous["candidates"][0]
        exact = self.graph("impact", candidate["id"], (candidate["repo"], "retry.go"))
        self.assertEqual(exact["resolution"], "exact")
        self.assertEqual(exact["changed"], [candidate])
        ranked = self.graph("impact", "retry invoice", *files)
        self.assertEqual(ranked["resolution"], "search_candidate")
        self.assertTrue(ranked["candidates"])

    def test_graph_stale_digest_only_invalidates_one_file(self):
        self.file.write_text(
            "package retry\nfunc RetryInvoice() {}\n"
            "func HandleInvoice() { RetryInvoice() }\n"
        )
        (self.repo / "retry_test.go").write_text(
            'package retry\nimport "testing"\n'
            "func TestHandleInvoice(t *testing.T) { HandleInvoice() }\n"
        )
        self.sync()
        self.db.execute(
            "UPDATE fc_file_provenance SET digest='stale' WHERE path='retry_test.go'"
        )
        repo = str(self.repo)
        files = ((repo, "retry.go"), (repo, "retry_test.go"))
        trace = self.graph("trace", "RetryInvoice", *files)
        self.assertGreater(len(trace["nodes"]), len(files))
        impact = self.graph("impact", "RetryInvoice", *files)
        self.assertIn(impact["candidate_tests"][0], impact["affected"])
        versions = impact["provenance_by_file"][repo]
        self.assertEqual(
            versions["retry.go"]["head"], git(self.repo, "rev-parse", "HEAD")
        )
        self.assertEqual(
            versions["retry_test.go"],
            dict(
                source="unknown",
                branch=None,
                head=None,
                dirty=None,
                file_state="unknown",
                reason="missing_snapshot",
            ),
        )

    def test_empty_graph_has_empty_provenance(self):
        self.sync()
        for name in ("trace", "impact"):
            with self.subTest(name=name):
                self.graph(name, "NoSuchSymbolZzz")

    def test_legacy_and_stale_metadata_are_unknown_until_refresh(self):
        self.sync()
        old = workspace.source(self.db, "retry.go")
        self.db.executescript(
            "DROP TABLE fc_file_provenance; DROP TABLE fc_repo_provenance;"
        )
        self.db.close()
        self.db = self.connect()
        self.assertEqual(self.info()["source"], "unknown")
        self.assertEqual(self.info()["file_state"], "unknown")
        self.assertEqual(self.sync()["changed"], 0)
        self.assertEqual(self.info()["source"], "worktree")
        self.write(7)
        self.sync()
        stale = provenance.lookup(self.db, **old)
        self.assertEqual(stale["source"], "unknown")
        self.assertEqual(stale["file_state"], "unknown")

    def test_failed_relink_keeps_the_previous_snapshot(self):
        self.sync()
        old = self.info()
        git(self.repo, "switch", "-qc", "another")
        self.write(5)
        git(self.repo, "commit", "-qam", "change")
        with (
            patch.object(index, "_link", side_effect=ValueError("test failure")),
            self.assertRaisesRegex(ValueError, "test failure"),
        ):
            self.sync()
        self.db.close()
        self.db = self.connect()
        self.assertEqual(self.info(), old)
        self.assertIn("maxAttempts = 3", workspace.read(self.db, "retry.go")["text"])

    def test_branch_switch_during_scan_retries_with_same_bytes(self):
        self.sync()
        self.write(7)
        capture = git_context.capture
        calls = 0

        def switch(root):
            nonlocal calls
            calls += 1
            if calls == 2:
                git(self.repo, "switch", "-qc", "new")
            return capture(root)

        with patch.object(git_context, "capture", switch):
            self.assertEqual(self.sync()["changed"], 1)
        self.assertEqual(calls, 4)
        self.assertEqual(self.info()["branch"], "new")
        self.assertEqual(self.info()["file_state"], "modified")
        self.assertIn("maxAttempts = 7", workspace.read(self.db, "retry.go")["text"])

    def test_repeated_edits_with_same_git_status_leave_snapshot_intact(self):
        self.sync()
        before = self.info()
        self.write(7)
        read = index._read_file

        def racing_read(path):
            data = read(path)
            path.write_bytes(data + b"\n")
            return data

        with (
            patch.object(index, "_read_file", racing_read),
            self.assertRaisesRegex(ValueError, "changed during indexing"),
        ):
            self.sync()
        self.assertEqual(self.info(), before)
        self.assertIn("maxAttempts = 3", workspace.read(self.db, "retry.go")["text"])
        self.assertEqual(self.sync()["changed"], 1)

    def test_failure_after_writing_provenance_rolls_back_both(self):
        self.sync()
        old = self.info()
        self.write(7)
        with (
            patch.object(index.routes, "refresh", side_effect=ValueError("failed")),
            self.assertRaisesRegex(ValueError, "failed"),
        ):
            self.sync()
        self.assertEqual(self.info(), old)
        self.assertEqual(self.sync()["changed"], 1)
        self.assertEqual(self.info()["file_state"], "modified")
