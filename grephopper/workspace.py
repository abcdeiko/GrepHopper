"""Workspace identity, grounded memory and bounded navigation."""

import hashlib
import json
import os
import re
import sqlite3
import uuid
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path

from . import index, knowledge
from . import memory as archive
from .lines import physical_lines
from .scope import active_repo, make_scope, sql_scope


def connect(path):
    path = Path(path).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with locked(path):
        return _open(path)


def _open(path):
    db = sqlite3.connect(path, timeout=60)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    knowledge.init(db)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS notes(id TEXT PRIMARY KEY,title TEXT,body TEXT,status TEXT);
        CREATE TABLE IF NOT EXISTS note_sources(note_id TEXT,repo TEXT,path TEXT,digest TEXT,
            PRIMARY KEY(note_id,repo,path));
    """)
    archive.init(db)
    legacy_graph = setting(db, "graph") is not None
    if legacy_graph:
        # Record dependencies before the graph is upgraded, even on a snapshot read.
        with db:
            archive.seed_legacy(db)
    index.init(db)
    if legacy_graph:
        with db:
            knowledge.prune(db)
            archive.invalidate(db)
            stats = setting(db, "last_sync")
            if stats:
                save(db, "last_sync", index.sync_stats(db, stats))
            db.execute("DELETE FROM settings WHERE key='graph'")
    return db


def build_snapshot(path, root, blobs):
    """Finish the graph and lexical postings before any read-only opens."""
    from . import search

    with closing(connect(path)) as db:
        roots = [str(root)]
        stats = index.sync(db, roots, graph="native", blobs=blobs)
        save(db, "roots", roots)
        save(db, "last_sync", stats)
        search.prepare_postings(db)
        db.commit()


@contextmanager
def open_snapshot(path, *, factory=index.PublishedIndex, read_only=True):
    mode = "ro" if read_only else "rw"
    if not read_only:
        factory = sqlite3.Connection
    with closing(
        sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, factory=factory)
    ) as db:
        db.row_factory = sqlite3.Row
        if read_only:
            db.execute("PRAGMA query_only=ON")
        yield db


def canonical(roots):
    paths = sorted({str(Path(r).expanduser().resolve(strict=True)) for r in roots})
    if not paths or any(not Path(r).is_dir() for r in paths):
        raise ValueError("Provide at least one existing repository directory")
    return paths


def default_path(roots):
    key = hashlib.sha256(json.dumps(roots).encode()).hexdigest()[:24]
    return (
        Path(os.getenv("XDG_CACHE_HOME") or Path.home() / ".cache")
        / "grephopper"
        / key
        / "index.sqlite3"
    )


def setting(db, key, default=None):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def save(db, key, value):
    db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, json.dumps(value)))


@contextmanager
def locked(path):
    # Serialize sync + retrieval even when an adapter commits its own transactions.
    import fcntl

    with open(str(path) + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def refresh(db, roots, graph=None):
    roots = canonical(roots)
    existing = setting(db, "roots")
    if existing and existing != roots:
        raise ValueError(
            "Database belongs to other roots. Use a separate --db or the original directories."
        )
    # Seed legacy notes while their original indexed dependencies still exist.
    seed_legacy = db.execute("""SELECT 1 FROM notes n
        LEFT JOIN note_tracking t ON n.id=t.note_id
        WHERE t.note_id IS NULL AND n.status!='stale' LIMIT 1""").fetchone()
    if seed_legacy:
        archive.seed_legacy(db)
    stats = index.sync(db, roots, graph=graph or "native")
    knowledge.prune(db)
    archive.invalidate(db)
    save(db, "roots", roots)
    save(db, "last_sync", stats)
    db.commit()
    return stats


def source(db, path, repo=""):
    rows = db.execute(
        """SELECT repo,path,digest FROM files
        WHERE path=? AND (?='' OR repo=?) ORDER BY repo LIMIT 5""",
        (path, repo, repo),
    ).fetchall()
    if len(rows) == 1:
        return dict(rows[0])
    if rows:
        choices = [row["repo"] for row in rows]
        raise ValueError(f"Ambiguous path {path!r}. Specify repo from {choices}")

    # Suggest only indexed paths in the selected repo. Never open a guessed file.
    target = Path(path)
    if exclusion := index.path_exclusion(target):
        raise ValueError(
            f"Path excluded by indexing rules: {path!r} "
            f"(current source={exclusion['source']}, rule={exclusion['rule']})"
        )
    suffix = "/" + target.name
    choices = db.execute(
        """SELECT repo,path FROM files
        WHERE (path=? OR substr(path, ?)=?) AND (?='' OR repo=?)
        ORDER BY repo,path LIMIT 5""",
        (target.name, -len(suffix), suffix, repo, repo),
    ).fetchall()
    if not choices:
        choices = db.execute(
            """SELECT repo,path,name,start,id AS symbol_id FROM symbols
            WHERE name=? AND kind NOT IN ('file','chunk','section')
            AND (?='' OR repo=?) ORDER BY repo,path,start,id LIMIT 5""",
            (target.stem, repo, repo),
        ).fetchall()
    message = f"Indexed path not found: {path!r}"
    if repo:
        message += f" in repo {repo!r}"
    if choices:
        suggestions = json.dumps(list(map(dict, choices)), ensure_ascii=False)
        message += f". Candidates: {suggestions}"
    raise ValueError(message)


def read(db, path="", repo="", start=None, end=None, *, symbol_id="", _provenance=None):
    if bool(path) == bool(symbol_id):
        raise ValueError("Provide exactly one of path or symbol_id")
    symbol = None
    if symbol_id:
        symbol = db.execute(
            """SELECT repo,path,start,end FROM symbols
            WHERE id=? AND (?='' OR repo=?)""",
            (symbol_id, repo, repo),
        ).fetchone()
        if not symbol:
            raise ValueError("Unknown symbol_id in the selected scope. Repeat search.")
        repo, path = symbol["repo"], symbol["path"]
    if start is None:
        start = symbol["start"] if symbol else 1
    if symbol and not symbol["start"] <= start <= symbol["end"]:
        raise ValueError(f"Start outside symbol. Retry with start={symbol['start']}")
    limit = min(start + 299, symbol["end"]) if symbol else max(1, start) + 299
    if end is None:
        end = limit if symbol else start + 99
    if start < 1 or not start <= end <= limit:
        raise ValueError(
            f"Request 1 to 300 consecutive lines (inclusive). Got start={start}, end={end}. "
            f"Retry with start={max(1, start)}, end={limit}"
        )
    ref = source(db, path, repo)
    body = db.execute(
        "SELECT body FROM files WHERE repo=? AND path=?", (ref["repo"], path)
    ).fetchone()[0]
    lines = physical_lines(body)
    if start > len(lines):
        raise ValueError(f"start={start} exceeds file length of {len(lines)} lines")
    snippet = lines[start - 1 : end]
    while len(snippet) > 1 and sum(map(len, snippet)) > 32000:
        snippet.pop()
    if len(snippet[0]) > 32000:
        raise ValueError("First line too long")
    if _provenance is not None:
        ref["provenance"] = _provenance(ref["repo"], ref["path"], ref["digest"])
    if symbol:
        ref.update(
            symbol_id=symbol_id, symbol_start=symbol["start"], symbol_end=symbol["end"]
        )
    last = start + len(snippet) - 1
    final = symbol["end"] if symbol else len(lines)
    return dict(
        ref,
        start=start,
        end=last,
        next_start=last + 1 if last < final else None,
        total_lines=len(lines),
        text="\n".join(snippet),
    )


def remember(db, title, body, sources, verified=False):
    if not title.strip() or not body.strip() or not sources:
        raise ValueError("Title, body and at least one indexed source are required")
    refs = {}
    for item in sources:
        ref = source(db, item["path"], item.get("repo", ""))
        if item.get("digest") and ref["digest"] != item["digest"]:
            raise ValueError("Source changed since it was read")
        refs[ref["repo"], ref["path"]] = ref
    uid = uuid.uuid4().hex
    status = "verified" if verified else "draft"
    db.execute("INSERT INTO notes VALUES (?,?,?,?)", (uid, title, body, status))
    db.executemany(
        "INSERT INTO note_sources VALUES (?,?,?,?)",
        [(uid, r, p, ref["digest"]) for (r, p), ref in refs.items()],
    )
    archive.track(db, uid)
    return dict(id=uid, status=status, sources=list(refs.values()))


def memory(db, limit=20, offset=0, query=""):
    result = []
    for row in db.execute("""SELECT n.id,n.title,substr(n.body,1,1200) AS body,
        length(n.body)>1200 AS truncated,n.status,t.created,t.reason AS stale_reason,
        r.provider FROM notes n LEFT JOIN note_tracking t ON n.id=t.note_id
        LEFT JOIN saved_research r ON n.id=r.note_id
        ORDER BY n.rowid DESC"""):
        if query and not any(
            query.casefold() in row[k].casefold() for k in ("title", "body")
        ):
            continue
        if offset:
            offset -= 1
            continue
        refs = db.execute(
            "SELECT repo,path,digest FROM note_sources WHERE note_id=?", (row["id"],)
        )
        result.append(dict(row, sources=list(map(dict, refs))))
        if len(result) >= limit:
            break
    return result


def verify(db, id):
    row = db.execute("SELECT status FROM notes WHERE id=?", (id,)).fetchone()
    if not row or row[0] == "stale":
        raise ValueError(
            "Unknown or stale note. Recheck the code and record a new note."
        )
    db.execute("UPDATE notes SET status='verified' WHERE id=?", (id,))
    return dict(id=id, status="verified")


def overview(db, *, _provenance=None):
    repos = []
    for root in setting(db, "roots", []):
        modules = Counter()
        for (path,) in db.execute("SELECT path FROM files WHERE repo=?", (root,)):
            modules[path.partition("/")[0] if "/" in path else "."] += 1
        hubs = db.execute(
            """SELECT s.name,s.path,s.start,count(*) AS incoming FROM symbols s
            JOIN edges e ON e.dst=s.id WHERE s.repo=? GROUP BY s.id
            ORDER BY incoming DESC,s.path,s.start LIMIT 10""",
            (root,),
        )
        kinds = db.execute(
            "SELECT kind,count(*) FROM symbols WHERE repo=? GROUP BY kind", (root,)
        )
        summary = dict(
            repo=root,
            files=modules.total(),
            top_directories=dict(modules.most_common(20)),
            symbols_by_kind=dict(kinds),
            frequently_referenced=list(map(dict, hubs)),
        )
        if _provenance is not None:
            summary["provenance"] = _provenance(root)
        repos.append(summary)
    stats = setting(db, "last_sync")
    if stats and isinstance(db, index.PublishedIndex):
        # Published indexes can predate the current statistics format.
        stats = index.sync_stats(db, stats)
    return dict(
        repositories=repos,
        edges_by_kind=dict(db.execute("SELECT kind,count(*) FROM edges GROUP BY kind")),
        memory=dict(db.execute("SELECT status,count(*) FROM notes GROUP BY status")),
        sync=stats,
    )


def grep(
    db,
    query,
    limit=20,
    offset=0,
    *,
    repo="",
    repos=None,
    language="",
    path_glob="",
    exclude_glob="",
    source="",
    whole_identifier=False,
    active_path="",
    _provenance=None,
):
    """Literal, case-sensitive lookup over indexed text, with stable pagination."""
    if not query or "\n" in query or "\r" in query:
        raise ValueError("Supply a single nonempty line")
    exact = (
        re.compile(r"(?<!\w)" + re.escape(query) + r"(?!\w)")
        if whole_identifier
        else None
    )
    if not repo and repos is None:
        repo = active_repo(db, active_path)
    scope = make_scope(repo, repos, language, path_glob, exclude_glob, source)
    where, args = sql_scope(db, scope, alias="f")
    results = []
    skip = offset
    for row in db.execute(
        f"""SELECT repo,path,digest,body FROM files f
        WHERE 1 {where} AND instr(body,?)>0 ORDER BY repo,path""",
        (*args, query),
    ):
        for line_no, line in enumerate(physical_lines(row["body"]), 1):
            if exact:
                match = exact.search(line)
                if not match:
                    continue
                pos = match.start()
            else:
                pos = line.find(query)
                if pos < 0:
                    continue
            if skip:
                skip -= 1
                continue
            if len(results) == limit:
                return dict(matches=results, next_offset=offset + limit)
            left = max(0, pos - 120)
            item = dict(
                repo=row["repo"],
                path=row["path"],
                digest=row["digest"],
                line=line_no,
                column=pos + 1,
                excerpt_start_column=left + 1,
                text=line[left : pos + len(query) + 180],
            )
            if _provenance is not None:
                item["provenance"] = _provenance(
                    row["repo"], row["path"], row["digest"]
                )
            results.append(item)
    return dict(matches=results, next_offset=None)


def routes(db, query="", limit=20, offset=0):
    rows = db.execute(
        """SELECT * FROM route_evidence WHERE instr(route,?)>0
        ORDER BY method,route,client_repo,client_path,client_line LIMIT ? OFFSET ?""",
        (query, limit + 1, offset),
    ).fetchall()
    return dict(
        candidates=list(map(dict, rows[:limit])),
        next_offset=offset + limit if len(rows) > limit else None,
        interpretation="Method and template matches across repositories. Confirm host, prefix and runtime routing.",
    )
