"""Browse repository-scoped modules and their cited evidence."""

import base64
import binascii
import json
import re
import sqlite3
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import PurePosixPath

_CONTAINERS = {
    "app",
    "apps",
    "code",
    "components",
    "features",
    "lib",
    "libs",
    "modules",
    "packages",
    "services",
    "source",
    "sources",
    "src",
}
_TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs"}
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_WORDS = re.compile(r"[^\W_]+")
_TEST_FILE = re.compile(r"(^|[_.-])(tests?|specs?)([_.-]|$)", re.IGNORECASE)
_PREFIX = "module_"


def _words(text):
    return _WORDS.findall(_CAMEL.sub(" ", text).casefold())


def _group(repo, path):
    parts = path.split("/")
    repository = _words(PurePosixPath(repo).name)
    for position, part in enumerate(parts[:-1]):
        if part.casefold() in _CONTAINERS or _words(part) == repository:
            continue
        return "/".join(parts[: position + 1]) + "/"
    return path


def _identifier(repo, group):
    raw = json.dumps([repo, group], ensure_ascii=False, separators=(",", ":"))
    return _PREFIX + base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode(identifier):
    try:
        if not identifier.startswith(_PREFIX) or len(identifier) > 4096:
            raise ValueError
        value = identifier[len(_PREFIX) :]
        repo, group = json.loads(
            base64.b64decode(
                value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
            )
        )
        if not isinstance(repo, str) or not isinstance(group, str):
            raise ValueError
        if _identifier(repo, group) != identifier:
            raise ValueError
    except (ValueError, TypeError, binascii.Error) as exc:
        raise ValueError(
            "Invalid feature ID. Use an ID returned by feature_map."
        ) from exc
    return repo, group


def _match(alias, repo, group):
    where = f"{alias}.repo=? AND {alias}.path"
    if group.endswith("/"):
        return f"{where}>=? AND {alias}.path<?", (repo, group, group[:-1] + "0")
    return f"{where}=?", (repo, group)


def _feature_ref(repo, group):
    return {
        "id": _identifier(repo, group),
        "repo": repo,
        "group": group,
        "label": group.rstrip("/").rsplit("/", 1)[-1],
        "grouping": "directory" if group.endswith("/") else "file",
    }


def _rows(db, statement, params=()):
    cursor = db.execute(statement, params)
    cursor.row_factory = sqlite3.Row
    return cursor


def _validate(limit, offset=0):
    if not 1 <= limit <= 50 or offset < 0:
        raise ValueError("Use a limit between 1 and 50 and a nonnegative offset")


def feature_map(db, query="", limit=20, offset=0, semantic=False):
    """List current structural feature groups, optionally filtered by names."""
    _validate(limit, offset)
    query = query.strip()
    if semantic and query:
        return _semantic_map(db, query, limit, offset)
    groups = Counter()
    for repo, path in db.execute("SELECT repo,path FROM files"):
        groups[repo, _group(repo, path)] += 1
    terms = set(_words(query))
    matches = {}

    def matching(text):
        if not terms:
            return query.casefold() in text.casefold()
        return terms.issubset(_words(text))

    for (repo, group), count in groups.items():
        if not query or matching(f"{PurePosixPath(repo).name} {group}"):
            matches[repo, group] = (2, count)
    if query:
        # ASCII fragments narrow the rows SQLite needs to return. The token
        # comparison below still checks boundaries and Unicode case folding.
        all_names = (
            "SELECT repo,path,name FROM symbols WHERE kind NOT IN ('file','chunk')"
        )
        fragments = sorted(
            (term for term in terms if term.isascii()),
            key=lambda term: (-len(term), term),
        )[:8]
        if fragments:
            all_names += (
                " AND (length(CAST(name AS BLOB))<>length(name) OR ("
                + " AND ".join("instr(lower(name),?)>0" for _ in fragments)
                + "))"
            )
        for repo, path, name in db.execute(all_names, fragments):
            if matching(name):
                key = repo, _group(repo, path)
                if key in groups:
                    matches.setdefault(key, (1, groups[key]))
    ordered = sorted(matches, key=lambda key: (-matches[key][0], -matches[key][1], key))
    page = ordered[offset : offset + limit]
    return {
        "query": query,
        "search_mode": "names",
        "features": [
            dict(_feature_ref(*key), indexed_files=groups[key]) for key in page
        ],
        "total": len(ordered),
        "next_offset": offset + limit if offset + limit < len(ordered) else None,
        "interpretation": "Inferred modules group indexed paths within one repository. Open a module to inspect its evidence.",
    }


def _semantic_map(db, query, limit, offset):
    from . import search

    row_factory = db.row_factory
    try:
        db.row_factory = sqlite3.Row
        ranked = search.search(db, query, limit=100)
    finally:
        db.row_factory = row_factory
    hits = defaultdict(list)
    for item in ranked:
        key = item["repo"], _group(item["repo"], item["path"])
        if len(hits[key]) < 3:
            hits[key].append(item)
    result = []
    for repo, group in list(hits)[offset : offset + limit]:
        own, args = _match("f", repo, group)
        count = db.execute(
            f"SELECT count(*) FROM files f WHERE {own}", args
        ).fetchone()[0]
        matches = []
        for hit in hits[repo, group]:
            row = db.execute(
                "SELECT digest FROM files WHERE repo=? AND path=?", (repo, hit["path"])
            ).fetchone()
            if row:
                matches.append(
                    dict(_symbol(dict(hit, digest=row[0])), reasons=hit["reasons"])
                )
        result.append(
            dict(_feature_ref(repo, group), indexed_files=count, matches=matches)
        )
    return {
        "query": query,
        "search_mode": "semantic",
        "candidate_limit": 100,
        "features": result,
        "total": len(hits),
        "next_offset": offset + limit if offset + limit < len(hits) else None,
        "interpretation": "Modules ranked by their highest ranked search match. Each module includes up to three cited matches. Search uses the workspace's configured retrieval options.",
    }


def _symbol(row):
    return {
        key: row[key]
        for key in ("id", "repo", "path", "name", "kind", "start", "end", "digest")
    }


def _entry_points(db, repo, group, limit):
    own, params = _match("s", repo, group)
    caller, caller_params = _match("caller", repo, group)
    rows = _rows(
        db,
        f"""
        WITH handlers AS (SELECT DISTINCT dst FROM route_evidence),
        candidates AS (
            SELECT s.id,s.repo,s.path,s.name,s.kind,s.start,s.end,f.digest,
                   substr(s.summary,1,480) AS summary, handlers.dst IS NOT NULL AS route,
                   EXISTS(SELECT 1 FROM edges e JOIN symbols caller ON caller.id=e.src
                          WHERE e.dst=s.id AND e.kind='calls' AND NOT ({caller})) AS caller
            FROM symbols s JOIN files f USING(repo,path) LEFT JOIN handlers ON handlers.dst=s.id
            WHERE {own} AND s.kind IN ('function','method','class','interface','struct','actor','protocol')
        ),
        ranked AS (
            SELECT *, row_number() OVER (
                PARTITION BY path
                ORDER BY route DESC,caller DESC,substr(name,1,1)='_',kind='method',start,id
            ) AS per_file_order FROM candidates
        )
        SELECT * FROM ranked
        ORDER BY route DESC,caller DESC,per_file_order,path,start,id LIMIT ?
        """,
        (*caller_params, *params, limit),
    )
    result = []
    for row in rows:
        reason = (
            "HTTP handler candidate"
            if row["route"]
            else "static caller outside module"
            if row["caller"]
            else "representative declaration"
        )
        result.append(dict(_symbol(row), summary=row["summary"], reason=reason))
    return result


def _dependencies(db, repo, group, limit):
    own, own_args = _match("s", repo, group)
    target, target_args = _match("d", repo, group)
    # Rank evidence within each target module and edge kind before pagination.
    # Otherwise one heavily referenced module can consume the whole result.
    db.create_function(
        "fc_feature_group", 2, lru_cache(maxsize=2048)(_group), deterministic=True
    )
    try:
        rows = _rows(
            db,
            f"""
            WITH ranked AS (
                SELECT s.id AS source_id,s.repo AS source_repo,s.path AS source_path,s.name AS source_name,
                       s.start AS source_start,s.end AS source_end,sf.digest AS source_digest,
                       d.id,d.repo,d.path,d.name,d.kind,d.start,d.end,df.digest,e.kind AS edge_kind,
                       e.confidence,e.origin,fc_feature_group(d.repo,d.path) AS target_group,
                       row_number() OVER (
                           PARTITION BY d.repo,fc_feature_group(d.repo,d.path),e.kind
                           ORDER BY e.confidence DESC,s.path,s.start,d.path,d.start,s.id,d.id
                       ) AS preference
                FROM symbols s JOIN files sf USING(repo,path)
                JOIN edge_evidence e ON e.src=s.id JOIN symbols d ON d.id=e.dst
                JOIN files df ON df.repo=d.repo AND df.path=d.path
                WHERE {own} AND NOT ({target})
            )
            SELECT * FROM ranked WHERE preference=1
            ORDER BY confidence DESC,source_path,source_start,repo,path,start,source_id,id,edge_kind
            LIMIT ?
            """,
            (*own_args, *target_args, limit + 1),
        ).fetchall()
    finally:
        db.create_function("fc_feature_group", 2, None)
    result = []
    for row in rows[:limit]:
        result.append(
            {
                "target_feature": _feature_ref(row["repo"], row["target_group"]),
                "source": {
                    key: row[f"source_{key}"]
                    for key in ("id", "repo", "path", "name", "start", "end", "digest")
                },
                "target": _symbol(row),
                "relationship": row["edge_kind"],
                "confidence": row["confidence"],
                "origin": row["origin"],
            }
        )
    return result, len(rows) > limit


def _is_test(path):
    parts = path.split("/")
    return any(part.casefold() in _TEST_DIRS for part in parts[:-1]) or bool(
        _TEST_FILE.search("_".join(_words(parts[-1])))
    )


def _test_candidates(db, repo, group, limit):
    own, params = _match("s", repo, group)
    rows = _rows(
        db,
        f"""
        SELECT t.id,t.repo,t.path,t.name,t.kind,t.start,t.end,f.digest,e.confidence
        FROM symbols s JOIN edges e ON e.dst=s.id JOIN symbols t ON t.id=e.src
        JOIN files f ON f.repo=t.repo AND f.path=t.path
        WHERE {own} AND e.kind='calls'
              AND (lower(t.path) LIKE '%test%' OR lower(t.path) LIKE '%spec%')
        ORDER BY e.confidence DESC,t.repo,t.path,t.start,t.id LIMIT ?
        """,
        (*params, min(200, 4 * limit)),
    )
    results = {}
    for row in rows:
        if _is_test(row["path"]):
            results.setdefault(
                (row["repo"], row["path"]),
                dict(
                    _symbol(row),
                    basis="static call from test file",
                    confidence=row["confidence"],
                ),
            )
        if len(results) >= limit:
            return list(results.values())
    group_name = _words(PurePosixPath(group.rstrip("/")).stem)
    if not group_name or set(group_name).issubset({"test", "tests", "spec", "specs"}):
        return list(results.values())
    for test_repo, path, digest in db.execute(
        "SELECT repo,path,digest FROM files WHERE repo=? ORDER BY path", (repo,)
    ):
        # A naming match is a discovery hint, including tests in a sibling folder.
        if _is_test(path) and set(group_name).issubset(_words(path)):
            results.setdefault(
                (test_repo, path),
                {
                    "repo": test_repo,
                    "path": path,
                    "digest": digest,
                    "basis": "filename or directory terms",
                },
            )
        if len(results) >= limit:
            break
    return list(results.values())


def _routes(db, repo, group, limit):
    # The route table stores both sides of each match with exact line numbers.
    if group.endswith("/"):
        match = """((r.client_repo=? AND r.client_path>=? AND r.client_path<?)
                    OR (r.server_repo=? AND r.server_path>=? AND r.server_path<?))"""
        side = (repo, group, group[:-1] + "0")
    else:
        match = "((r.client_repo=? AND r.client_path=?) OR (r.server_repo=? AND r.server_path=?))"
        side = (repo, group)
    return [
        dict(row)
        for row in _rows(
            db,
            f"""
        SELECT r.*, c.digest AS client_digest, s.digest AS server_digest
        FROM route_evidence r
        JOIN files c ON c.repo=r.client_repo AND c.path=r.client_path
        JOIN files s ON s.repo=r.server_repo AND s.path=r.server_path
        WHERE {match}
        ORDER BY r.method,r.route,r.client_repo,r.client_path,r.client_line,
                 r.server_repo,r.server_path,r.server_line LIMIT ?
        """,
            (*side, *side, limit),
        )
    ]


def _notes(db, repo, group, limit):
    own, args = _match("ns", repo, group)
    return [
        dict(
            row,
            sources=[
                dict(ref)
                for ref in _rows(
                    db,
                    """
            SELECT repo,path,digest FROM note_sources WHERE note_id=?
            ORDER BY repo,path LIMIT 30
            """,
                    (row["id"],),
                )
            ],
        )
        for row in _rows(
            db,
            f"""
            SELECT n.id,substr(n.title,1,256) AS title,substr(n.body,1,800) AS excerpt
            FROM notes n WHERE n.status='verified'
            AND EXISTS(SELECT 1 FROM note_sources ns WHERE ns.note_id=n.id AND {own})
            AND NOT EXISTS(SELECT 1 FROM note_sources ns LEFT JOIN files f USING(repo,path)
                           WHERE ns.note_id=n.id AND (f.digest IS NULL OR f.digest IS NOT ns.digest))
            ORDER BY n.rowid DESC LIMIT ?
            """,
            (*args, limit),
        )
    ]


def _generated(db, repo, group, limit):
    own, args = _match("s", repo, group)
    return [
        dict(
            _symbol(row),
            description=row["description"],
            model=row["model"],
            topics=json.loads(row["topics"]),
        )
        for row in _rows(
            db,
            f"""
        SELECT s.id,s.repo,s.path,s.name,s.kind,s.start,s.end,f.digest,
               substr(a.description,1,640) AS description,i.model,i.topics
        FROM symbols s JOIN files f USING(repo,path)
        JOIN annotations a ON a.symbol_id=s.id AND a.digest=f.digest
        JOIN annotation_info i ON i.symbol_id=s.id
        WHERE {own} ORDER BY s.path,s.start,s.id LIMIT ?
        """,
            (*args, limit),
        )
    ]


def _purpose(db, repo, group, entries):
    own, args = _match("s", repo, group)
    hints = [
        dict(
            _symbol(row), text=row["name"][:220], basis="indexed documentation heading"
        )
        for row in _rows(
            db,
            f"""
                 SELECT s.id,s.repo,s.path,s.name,s.kind,s.start,s.end,f.digest
                 FROM symbols s JOIN files f USING(repo,path)
                 WHERE {own} AND s.kind='section'
                 ORDER BY s.path,s.start,s.id LIMIT 3
                 """,
            args,
        )
    ]
    if not hints:
        hints = [
            dict(
                item,
                text=item["summary"] or item["name"],
                basis="indexed declaration or docstring",
            )
            for item in entries[:3]
        ]
    return hints


def feature(db, id, limit=20):
    """Show bounded source evidence and candidate relationships for one group."""
    _validate(limit)
    repo, group = _decode(id)
    own, args = _match("f", repo, group)
    count = db.execute(f"SELECT count(*) FROM files f WHERE {own}", args).fetchone()[0]
    # Enforce the same grouping as the map, including the boundary between
    # container directories and inferred modules.
    example = group + "_probe.py" if group.endswith("/") else group
    if not count or _group(repo, example) != group:
        raise ValueError(
            "Unknown feature ID in the current index. Refresh feature_map."
        )
    entries = _entry_points(db, repo, group, limit)
    dependencies, dependencies_truncated = _dependencies(db, repo, group, limit)
    return dict(
        _feature_ref(repo, group),
        indexed_files=count,
        purpose_hints=_purpose(db, repo, group, entries),
        entry_points=entries,
        outgoing_dependencies=dependencies,
        outgoing_dependencies_truncated=dependencies_truncated,
        candidate_tests=_test_candidates(db, repo, group, limit),
        route_candidates=_routes(db, repo, group, limit),
        verified_notes=_notes(db, repo, group, limit),
        model_generated_hints=_generated(db, repo, group, limit),
        interpretation="Structural group inferred from paths. Purpose hints are indexed text. Entry points, tests and dependencies are representative static candidates. Generated hints need source verification.",
    )
