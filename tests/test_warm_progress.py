"""Working-copy warm-up releases the workspace between committed batches."""

import io
import json
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from grephopper import cli, search
from tests.test_search import FakeEmbeddings


class WarmProgress(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = base / "index.sqlite3"
        root = base / "repo"
        root.mkdir()
        self.source = root / "steps.py"
        self.source.write_text("\n".join(f"def step_{n}(): return 1" for n in range(5)))
        self.args = ["--root", str(root), "--db", str(self.db), "warm"]
        self.provider = FakeEmbeddings()
        self.enterContext(
            patch.object(search, "configured_embeddings", return_value=self.provider)
        )
        self.enterContext(patch.object(cli, "_WARM_BATCH", 2))
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))

    def warm(self, *args):
        return cli.run(vars(cli.parser().parse_args([*self.args, *args])))

    def test_default_and_limit_still_call_prewarm_once(self):
        with patch.object(search, "prewarm", wraps=search.prewarm) as warm:
            self.assertEqual(self.warm("--limit", "3")["new"], 3)
            self.assertEqual(self.warm()["new"], 2)
        self.assertEqual(
            [call.kwargs["limit"] for call in warm.call_args_list], [3, 1000]
        )
        self.assertEqual(self.stderr.getvalue(), "")

    def test_progress_respects_limit_and_preserves_stdout_json(self):
        argv = ["grephopper", *self.args, "--limit", "3", "--progress"]
        with (
            patch.object(sys, "argv", argv),
            patch.object(cli.os, "umask"),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(cli.main(), 0)
        self.assertEqual(
            json.loads(out.getvalue()),
            dict(provider=self.provider.identity, new=3, covered=3, pending=2, total=5),
        )
        self.assertEqual(
            self.stderr.getvalue().splitlines(),
            [
                "warm: covered=2/5 new=2 pending=3",
                "warm: covered=3/5 new=3 pending=2",
            ],
        )

    def test_invalid_limits_and_conflicting_options(self):
        for limit in ("0", "-1", "10001"):
            with self.subTest(limit=limit), self.assertRaisesRegex(ValueError, "limit"):
                self.warm("--progress", "--limit", limit)
        with self.assertRaises(SystemExit):
            self.warm("--all", "--limit", "1000")
        self.assertEqual(self.provider.document_queries, 0)

    def test_all_can_resume_after_error(self):
        with patch.object(
            self.provider, "embed", side_effect=[[[0, 1]] * 2, ValueError("failed")]
        ):
            with self.assertRaisesRegex(ValueError, "failed"):
                self.warm("--all")
        resumed = self.warm("--all")
        self.assertEqual((resumed["new"], resumed["pending"]), (3, 0))
        self.assertEqual(self.warm("--all")["new"], 0)
        self.assertEqual(self.stderr.getvalue(), "")

    def test_missing_vectors_without_progress_is_an_error(self):
        with patch.object(
            search, "prewarm", side_effect=[dict(new=0, pending=1), AssertionError]
        ):
            with self.assertRaisesRegex(ValueError, "No embedding progress"):
                self.warm("--all")

    def test_concurrent_refresh_invalidates_old_vectors_and_bounds_the_pass(self):
        def reindex_once():
            if len(self.stderr.getvalue().splitlines()) != 1:
                return
            self.source.write_text(
                "\n".join(f"def step_{n}(): return renewal()" for n in range(6))
            )
            # The other process must be able to acquire the lock. Leave the
            # invalidated file for warm to pick up on its next prewarm call.
            subprocess.run(
                [sys.executable, "-m", "grephopper", "--db", str(self.db), "index"],
                capture_output=True,
                check=True,
                timeout=10,
            )

        self.assertEqual(self.warm("--limit", "1")["pending"], 4)
        with patch.object(self.stderr, "flush", side_effect=reindex_once):
            result = self.warm("--all", "--progress")
        # Four writes were budgeted. Refresh invalidated the pre-existing
        # vector and both vectors from the first batch.
        self.assertEqual(
            result,
            dict(provider=self.provider.identity, new=4, covered=2, pending=4, total=6),
        )
        with closing(sqlite3.connect(self.db)) as db:
            vectors = db.execute("SELECT vector FROM retrieval_vectors").fetchall()
        self.assertEqual(vectors, [(struct.pack("<2f", 1, 0),)] * 2)
        self.assertEqual(self.warm("--all")["new"], 4)
