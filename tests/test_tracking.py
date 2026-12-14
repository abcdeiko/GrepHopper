"""Tracking lifecycle, failure isolation and concurrent publication on local Git."""

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch

from grephopper import tracking as tr
from tests.test_search import FakeEmbeddings
from tests.test_tracking_git import git


class Tracking(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GREPHOPPER_")}
        env.update(GREPHOPPER_TRACK_HOME=str(self.root / "state"), HOME=str(self.root))
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.bare = self.root / "server.git"
        self.peer = self.root / "peer"
        git(self.root, "init", "--bare", "-q", "-b", "trunk", str(self.bare))
        git(self.root, "init", "-q", "-b", "trunk", str(self.peer))
        git(self.peer, "remote", "add", "origin", str(self.bare))
        (self.peer / "shared.py").write_text("def shared(): return 1\n")
        self.base = self.push("def initial(): return shared()")

    def push(self, source, ref="trunk"):
        (self.peer / "shop.py").write_text(source + "\n")
        git(self.peer, "add", "-A")
        git(self.peer, "commit", "-qm", "update")
        git(self.peer, "push", "-q", "origin", "HEAD:refs/heads/" + ref)
        return git(self.peer, "rev-parse", "HEAD")

    def register(self):
        return tr.add("app", str(self.peer))

    def test_storage_and_registration_boundaries(self):
        for repository in (self.peer, self.bare):
            folder = repository / "cache"
            with patch.dict(os.environ, GREPHOPPER_TRACK_HOME=str(folder)):
                with self.assertRaisesRegex(ValueError, "outside"):
                    self.register()
            self.assertFalse(folder.exists())
        git(self.peer, "push", "-q", "origin", "HEAD:refs/heads/copy")
        selected = tr.add("app", str(self.peer), include=["copy"])
        self.assertEqual(self.register()["branches"], selected["branches"])
        with self.assertRaisesRegex(ValueError, "excluded"), tr.snapshot("app"):
            pass
        with tr.snapshot("app", "copy") as (_, meta):
            self.assertEqual(meta["sha"], self.base)

    def test_live_registry_and_queries_do_not_wait_for_fetch(self):
        # A cycle reads the registry again even when it started out empty.
        tr._cycle(1, first=True)
        self.register()
        newest = self.push("def new_version(): return 42")
        checking, release = Event(), Event()
        fetch = tr.tracking_git.fetch

        def delayed(*args):
            checking.set()
            if not release.wait(5):
                raise TimeoutError
            return fetch(*args)

        with (
            ThreadPoolExecutor(1) as pool,
            patch.object(tr.tracking_git, "fetch", delayed),
        ):
            automatic = pool.submit(tr._cycle, 1)
            self.assertTrue(checking.wait(5))
            try:
                with tr.snapshot("app") as (db, meta):
                    self.assertEqual(meta["sha"], self.base)
                    self.assertEqual(
                        tr.search.search(db, "initial")[0]["name"], "initial"
                    )
            finally:
                release.set()
            automatic.result(timeout=10)
        with tr.snapshot("app") as (_, meta):
            self.assertEqual(meta["sha"], newest)
        tr.remove("app")
        with patch.object(tr.tracking_git, "fetch") as after_removal:
            tr._cycle(1)
            after_removal.assert_not_called()

    def test_registration_order_shared_sha_incremental_update_and_recreation(self):
        git(self.peer, "push", "-q", "origin", "HEAD:refs/heads/copy")
        sha = self.push("def new_feature(): return shared()", "a/feature")
        with patch.object(tr, "_build", wraps=tr._build) as build:
            info = self.register()
            self.assertEqual(
                [c.args[1] for c in build.call_args_list], [self.base, sha]
            )
            self.assertEqual(self.register()["branches"], info["branches"])
            tr.sync("app")
            self.assertEqual(build.call_count, 2)
        self.assertEqual(len(tr.status()["projects"]), 1)
        for name, source in [
            ("app", "https://example.invalid/team/app.git"),
            ("alias", str(self.bare)),
            ("../bad", str(self.bare)),
        ]:
            with self.assertRaises(ValueError):
                tr.add(name, source)
        uid = tr.project_id("app")
        with tr.snapshot("app", "a/feature") as (db, meta):
            self.assertEqual(meta["sha"], sha)
            self.assertEqual(tr.ws.setting(db, "last_sync")["changed"], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM edges").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM files")
        (self.peer / "shared.py").unlink()
        newest = self.push("def changed(): return 42", "a/feature")
        tr.sync("app")
        self.assertFalse(tr._path(uid, sha).exists())
        with tr.snapshot("app", "a/feature") as (db, meta):
            self.assertEqual(meta["sha"], newest)
            self.assertEqual(tr.ws.setting(db, "last_sync")["removed"], 1)
            self.assertFalse(tr.ws.grep(db, "new_feature")["matches"])
            self.assertFalse(db.execute("SELECT 1 FROM edges").fetchone())
        git(
            self.peer, "push", "-q", "-f", "origin", self.base + ":refs/heads/a/feature"
        )
        with patch.object(tr, "_build", side_effect=AssertionError):
            tr.sync("app")
            with tr.snapshot("app", "a/feature") as (_, meta):
                self.assertEqual(meta["sha"], self.base)
        git(self.peer, "push", "-q", "origin", "--delete", "a/feature", "copy")
        tr.sync("app")
        with (
            self.assertRaisesRegex(ValueError, "deleted"),
            tr.snapshot("app", "a/feature"),
        ):
            pass
        self.assertTrue(tr._path(uid, self.base).exists())
        git(self.peer, "push", "-q", "origin", "HEAD:refs/heads/a/feature")
        git(self.bare, "symbolic-ref", "HEAD", "refs/heads/a/feature")
        tr.sync("app")
        with tr.snapshot("app") as (_, meta):
            self.assertEqual((meta["branch"], meta["sha"]), ("a/feature", newest))

    def test_atomic_update_concurrent_sync_and_push_during_build(self):
        self.register()
        sha = self.push("def updating(): return 1")
        entered, resume = Event(), Event()
        build = tr._build

        def delayed(*args):
            entered.set()
            if not resume.wait(10):
                raise TimeoutError
            build(*args)

        with (
            patch.object(tr, "_build", side_effect=delayed) as builds,
            ThreadPoolExecutor(2) as pool,
        ):
            automatic = pool.submit(tr._cycle, 1)
            self.assertTrue(entered.wait(5))
            manual = pool.submit(tr.sync, "app")
            try:
                with tr.snapshot("app") as (db, meta):
                    self.assertEqual(meta["state"], "indexing")
                    self.assertEqual(meta["sha"], self.base)
                    self.assertEqual(meta["detected_sha"], sha)
                    self.assertIn("initial", tr.ws.read(db, "shop.py")["text"])
                latest = self.push("def latest(): return 2")
            finally:
                resume.set()
            automatic.result(timeout=10)
            self.assertEqual(
                manual.result(timeout=10)["branches"][0]["published_sha"], latest
            )
            self.assertEqual([c.args[1] for c in builds.call_args_list], [sha, latest])
        with tr.snapshot("app") as (db, meta):
            self.assertEqual(meta["sha"], latest)
            self.assertIn("latest", tr.ws.read(db, "shop.py")["text"])

    def test_failed_build_crash_and_restart(self):
        self.register()
        sha = self.push("def after_crash(): return shared()")
        git(self.peer, "push", "-q", "origin", "HEAD:refs/heads/new")
        with patch.object(tr.index, "sync", side_effect=ValueError("private content")):
            result = tr.sync("app")
        self.assertNotIn("private content", str(result))
        with tr.snapshot("app") as (db, meta):
            self.assertEqual(meta["state"], "error")
            self.assertEqual(meta["sha"], self.base)
            self.assertEqual(meta["detected_sha"], sha)
            self.assertIn("initial", tr.ws.read(db, "shop.py")["text"])
        with self.assertRaisesRegex(ValueError, "not ready"), tr.snapshot("app", "new"):
            pass
        # Abrupt watcher exit after the file rename, before the registry commit.
        crash = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import os\nfrom grephopper import tracking as tr\n"
                    "tr._publish = lambda *args: os._exit(47)\ntr.watch(0.1)"
                ),
            ],
            timeout=10,
        )
        self.assertEqual(crash.returncode, 47)
        self.assertFalse(tr.status()["watching"])
        with tr.snapshot("app") as (_, meta):
            self.assertEqual(meta["sha"], self.base)
        with (
            patch.object(tr.time, "sleep", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            tr.watch()
        for entry in tr.branches("app")["branches"]:
            self.assertEqual((entry["state"], entry["published_sha"]), ("ready", sha))
            self.assertIsNone(entry["error"])

    def test_reader_survives_replacement_and_removal(self):
        self.register()
        uid = tr.project_id("app")
        ordinary = self.root / "ordinary.sqlite3"
        ordinary.write_bytes(b"untouched")
        with tr.snapshot("app") as (db, _):
            self.push("def replacement(): return 1")
            tr.sync("app")
            tr.remove("app")
            self.assertEqual(tr.status()["projects"], [])
            with self.assertRaises(ValueError), tr.snapshot("app"):
                pass
            self.assertTrue(tr._path(uid, self.base).exists())
            self.assertIn("initial", tr.ws.read(db, "shop.py")["text"])
        tr._cycle(1)
        self.assertFalse(tr._directory(uid).exists())
        self.assertEqual(ordinary.read_bytes(), b"untouched")
        self.assertTrue((self.peer / "shop.py").is_file())

    def test_vectors_are_batched_and_optional(self):
        self.push("\n".join(f"def item_{n}(): return {n}" for n in range(7)))
        git(self.peer, "push", "-q", "origin", "HEAD:refs/heads/alias")
        provider = FakeEmbeddings()
        self.enterContext(patch.dict(os.environ, GREPHOPPER_E5_DIR="test"))
        self.enterContext(
            patch.object(tr.search, "configured_embeddings", return_value=provider)
        )
        self.enterContext(patch.object(tr, "_BATCH", 3))
        self.register()
        with tr.snapshot("app") as (db, _):
            self.assertEqual(tr.search.search(db, "item_1")[0]["name"], "item_1")
            self.assertEqual(provider.document_queries, 0)
        with patch.object(tr.search, "prewarm", side_effect=ValueError):
            self.assertFalse(tr._warm_round())
            status = tr.branches("app")["branches"][0]
            self.assertEqual(
                (status["state"], status["vectors"]["state"]), ("ready", "error")
            )
        pending = []
        for _ in range(5):
            more = tr._warm_round()
            a, b = tr.branches("app")["branches"]
            self.assertEqual(a["vectors"], b["vectors"])
            pending.append(a["vectors"]["pending"])
            if not more:
                break
        self.assertEqual(pending, [5, 2, 0])
        self.assertFalse(tr._warm_round())
        self.assertEqual(provider.document_queries, 8)

    def test_status_probes_do_not_impersonate_or_block_watch(self):
        self.register()
        barrier = Barrier(2, timeout=5)
        describe = tr._describe

        def together(db, row):
            barrier.wait()
            return describe(db, row)

        with patch.object(tr, "_describe", together), ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: tr.status()["watching"], range(2)))
        self.assertEqual(results, [False, False])
        with tr._lock("watch"), tr._lock("presence"):
            self.assertTrue(tr.status()["watching"])
            with self.assertRaisesRegex(ValueError, "already running"):
                tr.watch()
        self.assertFalse(tr.status()["watching"])

    def test_outage_and_manual_failure_use_active_watcher_interval(self):
        first = self.register()
        other = self.root / "other.git"
        git(self.root, "clone", "--bare", "-q", str(self.bare), str(other))
        tr.add("other", str(other))
        offline = self.root / "offline.git"
        self.bare.rename(offline)
        git(self.peer, "remote", "set-url", "origin", str(other))
        new = self.push("def other(): return 42")
        with patch.object(tr.time, "time", return_value=100) as clock:
            failed = tr.sync("app")
            self.assertEqual(failed["last_success"], first["last_success"])
            self.assertEqual(failed["branches"], first["branches"])
            with tr.snapshot("app") as (db, meta):
                self.assertEqual(meta["sha"], self.base)
                self.assertIn("ls-remote", meta["error"])
                self.assertIn("initial", tr.ws.read(db, "shop.py")["text"])
            clock.return_value = 101
            tr._cycle(1)
            self.assertEqual(tr.branches("app")["failures"], 1)
            with tr.snapshot("other") as (db, meta):
                self.assertEqual(meta["sha"], new)
                self.assertNotIn("initial", tr.ws.read(db, "shop.py")["text"])
            clock.return_value = 102
            tr._cycle(1)
            self.assertEqual(tr.branches("app")["failures"], 2)
            offline.rename(self.bare)
            clock.return_value = 105
            tr._cycle(1)
            self.assertTrue(tr.branches("app")["error"])
            clock.return_value = 106
            tr._cycle(1)
            self.assertIsNone(tr.branches("app")["error"])
