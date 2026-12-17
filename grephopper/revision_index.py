"""A process-local, single-entry cache of private Git snapshots."""

import tempfile
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from threading import Lock

from . import index, revisions, tracking_git, workspace

MAX_CACHE_BYTES = 256 * 1024 * 1024


def _temporary_directory(roots):
    # TMPDIR may itself be inside a served checkout.
    for candidate in (tempfile.gettempdir(), "/tmp"):
        parent = Path(candidate).resolve()
        if not any(parent.is_relative_to(root) for root in roots):
            return tempfile.TemporaryDirectory(prefix="grephopper-revision-", dir=parent)
    raise ValueError("Choose a temporary directory outside the workspace")


class Cache(AbstractContextManager):
    """Keep the reader pinned until the tool finishes, including on eviction."""

    def __init__(self, roots=()):
        self._roots = tuple(roots)
        self._lock = Lock()
        self._key = None
        self._directory = None

    def _clear(self):
        self._key = None
        if self._directory is not None:
            self._directory.cleanup()
            self._directory = None

    def __exit__(self, *exc):
        with self._lock:
            self._clear()

    @contextmanager
    def snapshot(self, root, revision):
        with self._lock:
            keep = False
            try:
                # Never serve a deleted ref or reuse the name of a branch as a key.
                sha = revisions.resolve(root, revision)
                key = (root, sha)
                if key != self._key:
                    self._clear()
                    self._directory = _temporary_directory(self._roots or (root,))
                path = Path(self._directory.name) / "index.sqlite3"
                if self._key is None:
                    blobs = tracking_git.local_blobs(Path(root), sha)
                    workspace.build_snapshot(path, root, blobs)
                    self._key = key
                with workspace.open_snapshot(path, factory=index.RevisionIndex) as db:
                    yield db, sha
                keep = path.stat().st_size <= MAX_CACHE_BYTES
            finally:
                if not keep:
                    self._clear()
