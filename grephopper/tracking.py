"""Published Git snapshots. Only the synchronizer talks to the remote.

The writer lock serializes discovery through publication, including manual sync.
Readers pin their database before looking up the current SHA. Only reclamation
needs an exclusive reader lock, and skips busy snapshots instead of waiting.
"""

import fcntl
import json
import math
import os
import re
import shutil
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from threading import Event, Thread

from . import index, search, tracking_git
from . import workspace as ws

_SCHEMA = """
CREATE TABLE IF NOT EXISTS projects(
    id TEXT PRIMARY KEY, project TEXT UNIQUE NOT NULL, url TEXT UNIQUE NOT NULL,
    includes TEXT NOT NULL, excludes TEXT NOT NULL, default_branch TEXT,
    last_success TEXT, error TEXT, failures INTEGER NOT NULL DEFAULT 0,
    failed_at REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS branches(
    id TEXT REFERENCES projects ON DELETE CASCADE,
    branch TEXT NOT NULL, detected_sha TEXT NOT NULL, published_sha TEXT,
    state TEXT NOT NULL, error TEXT, PRIMARY KEY(id,branch));
CREATE INDEX IF NOT EXISTS published ON branches(id,published_sha);
CREATE INDEX IF NOT EXISTS detected ON branches(id,detected_sha);
CREATE TABLE IF NOT EXISTS snapshots(
    id TEXT REFERENCES projects ON DELETE CASCADE,
    sha TEXT NOT NULL, vectors TEXT NOT NULL, PRIMARY KEY(id,sha));
CREATE TABLE IF NOT EXISTS retired(id TEXT PRIMARY KEY);
"""


def _home():
    base = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
    root = Path(os.getenv("GREPHOPPER_TRACK_HOME") or base / "grephopper/tracking")
    if not root.is_absolute():
        raise ValueError("Tracking storage requires an absolute path")
    return root.resolve()


@contextmanager
def _lock(name, *, shared=False, wait=True):
    root = _home()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / f"{name}.lock").open("a") as handle:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        try:
            fcntl.flock(handle, mode if wait else mode | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


@contextmanager
def _registry():
    root = _home()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / "registry.sqlite3", timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(_SCHEMA)
        yield db


def _project(db, project, expected_id=None):
    row = db.execute("SELECT * FROM projects WHERE project=?", (project,)).fetchone()
    if not row or (expected_id is not None and row["id"] != expected_id):
        raise ValueError("Unknown or removed project. Check track status.")
    return row


def project_id(project):
    with _registry() as db:
        return _project(db, project)["id"]


def _describe(db, row):
    branches = []
    for branch in db.execute(
        """SELECT b.branch,b.detected_sha,b.published_sha,b.state,b.error,s.vectors
           FROM branches b LEFT JOIN snapshots s
           ON b.id=s.id AND b.published_sha=s.sha
           WHERE b.id=? ORDER BY b.branch=? DESC,b.branch""",
        (row["id"], row["default_branch"]),
    ):
        branches.append(dict(branch, vectors=json.loads(branch["vectors"] or "null")))
    return dict(
        project=row["project"],
        default_branch=row["default_branch"],
        include=json.loads(row["includes"]),
        exclude=json.loads(row["excludes"]),
        last_success=row["last_success"],
        error=row["error"],
        failures=row["failures"],
        branches=branches,
    )


def branches(project, *, expected_id=None):
    with _registry() as db:
        db.execute("BEGIN")
        return _describe(db, _project(db, project, expected_id))


def status():
    # Probes coexist and never compete for the single watcher slot.
    with _lock("presence", shared=True, wait=False) as idle:
        watching = not idle
    with _registry() as db:
        db.execute("BEGIN")
        projects = db.execute("SELECT * FROM projects ORDER BY project")
        return dict(watching=watching, projects=[_describe(db, p) for p in projects])


def _directory(uid):
    return _home() / "projects" / uid


def _path(uid, sha):
    return _directory(uid) / "snapshots" / sha / "index.sqlite3"


@contextmanager
def _open(path, *, read_only=True):
    mode = "ro" if read_only else "rw"
    factory = index.PublishedIndex if read_only else sqlite3.Connection
    with closing(
        sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, factory=factory)
    ) as db:
        db.row_factory = sqlite3.Row
        if read_only:
            db.execute("PRAGMA query_only=ON")
        yield db


@contextmanager
def snapshot(project, branch=None, *, expected_id=None):
    """Resolve and pin a single publication for the lifetime of a tool call."""
    with _lock("readers", shared=True):
        with _registry() as db:
            db.execute("BEGIN")
            p = _project(db, project, expected_id)
            if branch is None:
                branch = p["default_branch"]
                if not branch:
                    raise ValueError("Remote HEAD unavailable. Check track branches.")
            row = db.execute(
                "SELECT * FROM branches WHERE id=? AND branch=?", (p["id"], branch)
            ).fetchone()
            if not row:
                raise ValueError(
                    "Unknown, excluded or deleted branch. Check track branches."
                )
            sha = row["published_sha"]
            if not sha:
                raise ValueError(
                    f"Branch index not ready ({row['error'] or row['state']})"
                )
            meta = dict(
                project=project,
                branch=branch,
                sha=sha,
                detected_sha=row["detected_sha"],
                state=row["state"],
                error=row["error"] or p["error"],
                last_success=p["last_success"],
            )
        with _open(_path(p["id"], sha)) as src:
            yield src, meta


def _collect(db):
    """Called under writer lock. Reap only GrepHopper-owned directories."""
    with _lock("readers", wait=False) as safe:
        if not safe:
            return
        for (uid,) in db.execute("SELECT id FROM retired").fetchall():
            path = _directory(uid)
            if path.exists():
                shutil.rmtree(path)
            with db:
                db.execute("DELETE FROM retired WHERE id=?", (uid,))
        for (uid,) in db.execute("SELECT id FROM projects"):
            directory = _directory(uid) / "snapshots"
            if not directory.exists():
                continue
            keep = {
                r[0]
                for r in db.execute(
                    "SELECT published_sha FROM branches WHERE id=?", (uid,)
                )
            }
            for path in directory.iterdir():
                if path.name not in keep:
                    shutil.rmtree(path)
            with db:
                db.execute(
                    """DELETE FROM snapshots WHERE id=? AND NOT EXISTS
                       (SELECT 1 FROM branches b WHERE b.id=snapshots.id
                        AND b.published_sha=snapshots.sha)""",
                    (uid,),
                )


def remove(project):
    with _lock("writer"), _registry() as db:
        uid = _project(db, project)["id"]
        with db:
            db.execute("INSERT INTO retired VALUES (?)", (uid,))
            db.execute("DELETE FROM projects WHERE id=?", (uid,))
        _collect(db)
        return dict(removed=project)


def _build(uid, sha, seed):
    """Stage a complete database, including lexical postings, before publication."""
    target = _path(uid, sha)
    root = _directory(uid)
    stage = target.parent.parent / ".building"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(mode=0o700, parents=True)
    path = stage / target.name
    if seed is not None:
        with _open(_path(uid, seed)) as source, closing(sqlite3.connect(path)) as copy:
            source.backup(copy)
    with closing(ws.connect(path)) as db:
        roots = [str(root)]
        blobs = tracking_git.blobs(root / "git", sha)
        stats = index.sync(db, roots, graph="native", blobs=blobs)
        ws.save(db, "roots", roots)
        ws.save(db, "last_sync", stats)
        search.prepare_postings(db)
        db.commit()
    stage.rename(target.parent)


def _discover(db, p, default, heads):
    uid = p["id"]
    include, exclude = json.loads(p["includes"]), json.loads(p["excludes"])
    selected = {
        name: sha
        for name, sha in heads.items()
        if (not include or any(fnmatchcase(name, pat) for pat in include))
        and not any(fnmatchcase(name, pat) for pat in exclude)
    }
    previous = {
        b["branch"]: b["published_sha"]
        for b in db.execute(
            "SELECT branch,published_sha FROM branches WHERE id=?", (uid,)
        )
    }
    jobs = {}
    with db:
        db.execute(
            """UPDATE projects SET default_branch=?, last_success=?, error=NULL,
               failures=0, failed_at=0 WHERE id=?""",
            (default, datetime.now(timezone.utc).isoformat(), uid),
        )
        db.executemany(
            "DELETE FROM branches WHERE id=? AND branch=?",
            ((uid, b) for b in previous.keys() - selected.keys()),
        )
        for name in sorted(selected, key=lambda n: (n != default, n)):
            sha = selected[name]
            old = previous.get(name)
            if old == sha and _path(uid, sha).is_file():
                db.execute(
                    """UPDATE branches SET detected_sha=?, state='ready', error=NULL
                       WHERE id=? AND branch=? AND state!='ready'""",
                    (sha, uid, name),
                )
                continue
            db.execute(
                """INSERT INTO branches VALUES (?,?,?,?,'indexing',NULL)
                   ON CONFLICT(id,branch) DO UPDATE SET detected_sha=excluded.detected_sha,
                   state='indexing',error=NULL""",
                (uid, name, sha, old),
            )
            jobs.setdefault(sha, old)
    return jobs


def _publish(db, uid, sha):
    initial = "queued" if os.getenv("GREPHOPPER_E5_DIR") else "disabled"
    with db:
        db.execute(
            "INSERT OR IGNORE INTO snapshots VALUES (?,?,?)",
            (uid, sha, json.dumps(dict(state=initial))),
        )
        db.execute(
            """UPDATE branches SET published_sha=?,state='ready',error=NULL
               WHERE id=? AND detected_sha=?""",
            (sha, uid, sha),
        )


def _failure(exc):
    # Do not expose source excerpts, raw Git stderr or model diagnostics.
    if isinstance(exc, tracking_git.GitError):
        return str(exc)
    if isinstance(exc, sqlite3.Error):
        return getattr(exc, "sqlite_errorname", "SQLite error")
    if isinstance(exc, OSError) and exc.errno:
        return os.strerror(exc.errno)
    return type(exc).__name__


def _update(db, p):
    uid = p["id"]
    # One immediate catch-up after a build, then yield to the other projects.
    for _ in range(2):
        try:
            default, heads = tracking_git.fetch(_directory(uid) / "git", p["url"])
        except (ValueError, OSError) as exc:
            with db:
                db.execute(
                    "UPDATE projects SET error=?, failures=failures+1, failed_at=? WHERE id=?",
                    (_failure(exc), time.time(), uid),
                )
            return
        jobs = _discover(db, p, default, heads)
        if not jobs:
            return
        built = failed = False
        for sha, seed in jobs.items():
            try:
                if not _path(uid, sha).is_file():
                    if not seed or not _path(uid, seed).is_file():
                        row = db.execute(
                            "SELECT sha FROM snapshots WHERE id=? LIMIT 1", (uid,)
                        ).fetchone()
                        seed = row[0] if row and _path(uid, row[0]).is_file() else None
                    _build(uid, sha, seed)
                    built = True
                _publish(db, uid, sha)
            except Exception as exc:
                with db:
                    db.execute(
                        """UPDATE branches SET state='error',error=?
                           WHERE id=? AND detected_sha=?""",
                        (f"Indexing failed ({_failure(exc)})", uid, sha),
                    )
                failed = True
        if not built or failed:
            return


def add(project, source, remote="origin", include=None, exclude=None):
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", project):
        raise ValueError("Invalid project name")
    url = tracking_git.resolve(source, remote, storage=_home())
    if any(
        not s or len(s) > 1024 or not s.isprintable()
        for s in [*(include or []), *(exclude or [])]
    ):
        raise ValueError("Invalid branch pattern")
    with _lock("writer"), _registry() as db:
        prior = db.execute(
            "SELECT * FROM projects WHERE project=? OR url=?", (project, url)
        ).fetchone()
        if prior and (prior["project"] != project or prior["url"] != url):
            raise ValueError("Project name or remote is already registered")
        uid = prior["id"] if prior else uuid.uuid4().hex
        with db:
            if not prior or include is not None or exclude is not None:
                db.execute(
                    """INSERT INTO projects(id,project,url,includes,excludes) VALUES(?,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET includes=excluded.includes,
                       excludes=excluded.excludes""",
                    (
                        uid,
                        project,
                        url,
                        json.dumps(include or []),
                        json.dumps(exclude or []),
                    ),
                )
        _update(db, _project(db, project))
        _collect(db)
        return _describe(db, _project(db, project))


def sync(project):
    with _lock("writer"), _registry() as db:
        _update(db, _project(db, project))
        _collect(db)
        return _describe(db, _project(db, project))


_BATCH = 128


def _warm(db, uid, sha, progress):
    with _lock("readers", shared=True):
        if not db.execute(
            "SELECT 1 FROM branches WHERE id=? AND published_sha=?", (uid, sha)
        ).fetchone():
            return False
        try:
            provider = search.configured_embeddings()
            if (
                progress.get("provider") == provider.identity
                and progress.get("pending") == 0
            ):
                return False
            with _open(_path(uid, sha), read_only=False) as src:
                coverage = search.prewarm(src, limit=_BATCH)
            pending = coverage["pending"]
            if pending and not coverage["new"]:
                raise ValueError("No embedding progress")
            progress = dict(coverage, state="warming" if pending else "ready")
        except Exception as exc:
            progress = dict(
                state="error", error=f"Vector calculation failed ({_failure(exc)})"
            )
        with db:
            db.execute(
                "UPDATE snapshots SET vectors=? WHERE id=? AND sha=?",
                (json.dumps(progress), uid, sha),
            )
        return progress["state"] == "warming"


def _warm_round(stop=None):
    # One bounded batch per active SHA before starting a second batch on any.
    more = False
    with _registry() as db:
        jobs = db.execute(
            """SELECT s.* FROM snapshots s WHERE EXISTS
               (SELECT 1 FROM branches b WHERE b.id=s.id AND b.published_sha=s.sha)"""
        ).fetchall()
        for uid, sha, progress in jobs:
            if stop is not None and stop.is_set():
                break
            more |= _warm(db, uid, sha, json.loads(progress))
    return more


def _vectors(stop):
    while not stop.is_set():
        try:
            if _warm_round(stop):
                continue
        except (sqlite3.Error, OSError):
            # A transient registry failure must not permanently stop the worker.
            pass
        stop.wait(2)


def _cycle(interval, *, first=False):
    with _registry() as db:
        projects = db.execute("SELECT id FROM projects ORDER BY project").fetchall()
        for (uid,) in projects:
            with _lock("writer"):
                p = db.execute("SELECT * FROM projects WHERE id=?", (uid,)).fetchone()
                if not p:
                    continue
                if not first and p["failures"]:
                    delay = interval * 2 ** min(6, p["failures"])
                    if time.time() - p["failed_at"] < delay:
                        continue
                _update(db, p)
        with _lock("writer"):
            _collect(db)


def watch(interval=300):
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("Expected a positive interval in seconds")
    with _lock("watch", wait=False) as acquired:
        if not acquired:
            raise ValueError("A watcher is already running")
        with _lock("presence"):
            _watch_loop(interval)


def _watch_loop(interval):
    stop = Event()
    worker = None
    if os.getenv("GREPHOPPER_E5_DIR", "").strip():
        worker = Thread(target=_vectors, args=(stop,), daemon=True)
        worker.start()
    try:
        first = True
        while True:
            started = time.monotonic()
            _cycle(interval, first=first)
            first = False
            time.sleep(max(0, interval - (time.monotonic() - started)))
    finally:
        stop.set()
        if worker:
            worker.join()
