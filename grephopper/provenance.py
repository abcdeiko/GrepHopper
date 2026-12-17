"""Git context of the indexed bytes. Readers never consult the live checkout."""

import hashlib


def init(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS fc_repo_provenance(
            repo TEXT PRIMARY KEY, source TEXT NOT NULL, branch TEXT, head TEXT,
            dirty INTEGER, reason TEXT
        );
        CREATE TABLE IF NOT EXISTS fc_file_provenance(
            repo TEXT, path TEXT, digest TEXT NOT NULL, oid TEXT, file_state TEXT NOT NULL,
            PRIMARY KEY(repo,path)
        );
    """)


def _blob_oid(body, size):
    raw = body.encode("utf-8")
    algorithm = {40: "sha1", 64: "sha256"}[size]
    h = hashlib.new(algorithm, usedforsecurity=False)
    h.update(f"blob {len(raw)}\0".encode())
    h.update(raw)
    return h.hexdigest()


def _updates(db, repo, snapshot, changes):
    # Hash only on a cache miss. The SHA-256 file digest has no Git blob header.
    for path, digest, old_digest, oid, old_state in db.execute(
        """SELECT f.path,f.digest,p.digest,p.oid,p.file_state FROM files f
           LEFT JOIN fc_file_provenance p USING(repo,path) WHERE f.repo=?""",
        (repo,),
    ):
        cached = oid if digest == old_digest else None
        if snapshot.source != "worktree":
            state = "unknown"
        elif path not in snapshot.tracked:
            state = "untracked"
        elif path not in snapshot.blobs:
            state = "added"
        else:
            expected = snapshot.blobs[path]
            if not cached or len(cached) != len(expected):
                if (repo, path) in changes:
                    body = changes[repo, path][1]
                else:
                    # Previously untracked file or a database predating this cache.
                    body = db.execute(
                        "SELECT body FROM files WHERE repo=? AND path=?", (repo, path)
                    ).fetchone()[0]
                cached = _blob_oid(body, len(expected))
            state = "matches_head" if cached == expected else "modified"
        if (digest, cached, state) != (old_digest, oid, old_state):
            yield repo, path, digest, cached, state


def record(db, snapshots, changes, removed):
    """Replace provenance in the same transaction as the file inventory."""
    for (repo,) in db.execute("SELECT repo FROM fc_repo_provenance").fetchall():
        if repo not in snapshots:
            db.execute("DELETE FROM fc_repo_provenance WHERE repo=?", (repo,))
            db.execute("DELETE FROM fc_file_provenance WHERE repo=?", (repo,))
    db.executemany("DELETE FROM fc_file_provenance WHERE repo=? AND path=?", removed)
    for repo, snap in snapshots.items():
        db.execute(
            """INSERT INTO fc_repo_provenance VALUES (?,?,?,?,?,?)
            ON CONFLICT(repo) DO UPDATE SET source=excluded.source,branch=excluded.branch,
            head=excluded.head,dirty=excluded.dirty,reason=excluded.reason""",
            (repo, snap.source, snap.branch, snap.head, snap.dirty, snap.reason),
        )
        db.executemany(
            """INSERT INTO fc_file_provenance VALUES (?,?,?,?,?)
            ON CONFLICT(repo,path) DO UPDATE SET digest=excluded.digest,
            oid=excluded.oid,file_state=excluded.file_state""",
            list(_updates(db, repo, snap, changes)),
        )


def lookup(db, repo, path=None, digest=None):
    """A missing or mismatched snapshot cannot certify a file or a checkout."""
    if path is None:
        row = db.execute(
            "SELECT source,branch,head,dirty,reason,NULL FROM fc_repo_provenance WHERE repo=?",
            (repo,),
        ).fetchone()
    else:
        row = db.execute(
            """SELECT source,branch,head,dirty,reason,file_state
            FROM fc_repo_provenance JOIN fc_file_provenance USING(repo)
            JOIN files USING(repo,path,digest)
            WHERE repo=? AND path=? AND (? IS NULL OR digest=?)""",
            (repo, path, digest, digest),
        ).fetchone()
    source, branch, head, dirty, reason, state = row or (
        "unknown",
        None,
        None,
        None,
        "missing_snapshot",
        "unknown",
    )
    info = dict(
        source=source,
        branch=branch,
        head=head,
        dirty=bool(dirty) if dirty is not None else None,
    )
    if reason:
        info["reason"] = reason
    if path is not None:
        info["file_state"] = state
    return info
