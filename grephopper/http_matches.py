"""Cite an HTTP verb and literal route from the same operation."""

import re
from bisect import bisect_left
from collections import Counter
from pathlib import PurePosixPath

from . import index, routes
from .lines import normalize_newlines
from .scope import source_type, sql_scope

_VERBS = "|".join(sorted(routes.METHODS))
_REQUEST = re.compile(
    rf"""\b({_VERBS})\s+["'\x60]?((?:https?://|/|\w+/)[\w./:~{{}}$<>-]+)""", re.I
)
_PARAMETER = re.compile(r"(?<=/)(?:\$\w+|\\\([\w.]+\))(?=[/?#]|$)")
_CALL = re.compile(
    rf"""\b(?:
        (?:send|request|execute)\s*\(\s*(?:method\s*[:=]\s*)?
            "({_VERBS})"\s*,\s*(?:(?:url|path)\s*[:=]\s*)?
        |({_VERBS})\s*\(\s*
    )"([^"\n]+)"(?=\s*[,)])""",
    re.I | re.X,
)
_FIELD = re.compile(
    r'\b(?:let|val|var)\s+(method|path)(?:\s*:\s*[\w.]+)?\s*[={]\s*"([^"\n]+)"'
    r"(?=[ \t]*(?:[;}]|$))",
    re.M,
)


def _parts(route):
    if not route:
        return None
    if not route.startswith(("/", "http://", "https://", "${")):
        route = "/" + route
    return routes._path(_PARAMETER.sub("{id}", route))


def _sites(path, body):
    suffix = PurePosixPath(path).suffix.lower()
    # Ignore apparent calls inside comments and strings. Keep offsets intact
    # so the literal arguments can still be read from the original text.
    code = index._MASK.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), body)
    if suffix == ".py" or suffix in routes.SCRIPT:
        parser = routes._python if suffix == ".py" else routes._javascript
        lines = code.split("\n")
        for _, verb, route, line in parser(body):
            # The existing route parsers report the first line of the call.
            # Include its arguments when the URL or method is on another line.
            depth = 0
            for end in range(line, min(line + 16, len(lines) + 1)):
                depth += lines[end - 1].count("(") - lines[end - 1].count(")")
                if depth <= 0:
                    yield verb, route, line, end
                    break
        return

    newlines = [m.start() for m in re.finditer("\n", body)]
    for call in _CALL.finditer(body):
        if code[call.start()] != " ":
            start = bisect_left(newlines, call.start()) + 1
            yield call[1] or call[2], call[3], start, start + call[0].count("\n")

    # Adjacent properties of a request type may appear in either order. Never
    # cross a closing brace or another declaration to reach the second field.
    previous = None
    for field in _FIELD.finditer(body):
        if code[field.start()] == " ":
            continue
        if previous and not body[previous.end() : field.start()].strip(" \t\n;"):
            pair = dict([previous.groups(), field.groups()])
            if "method" in pair and "path" in pair:
                first = bisect_left(newlines, previous.start()) + 1
                last = bisect_left(newlines, field.end()) + 1
                yield pair["method"], pair["path"], first, last
                previous = None
                continue
        previous = field


def http_matches(db, query, scope, limit):
    """Return None for ordinary queries, [] for an absent explicit operation."""
    request = _REQUEST.search(query)
    if not request or not (parts := _parts(request[2].rstrip("."))):
        return None
    # Keep ordinary questions such as "get src/server.py" on the normal ranker.
    if not request[1].isupper() and not request[2].startswith(("/", "http")):
        return None
    from .search import _terms

    verb = request[1].upper()
    terms = list(_terms(request[0]))
    needle = max((part for part in parts if part != "{}"), key=len, default="/")
    where, args = sql_scope(db, scope, alias="f")
    matches = {}
    for repo, path, body in db.execute(
        f"""SELECT repo,path,body FROM files f
        WHERE instr(body,?)>0 {where} ORDER BY repo,path""",
        (needle, *args),
    ):
        for method, route, start, end in _sites(path, normalize_newlines(body)):
            if method.upper() != verb or _parts(route) != parts:
                continue
            row = db.execute(
                """SELECT id,repo,path,name,kind,summary,description
                FROM retrieval_docs WHERE repo=? AND path=? AND start<=? AND end>=?
                ORDER BY kind IN ('file','chunk'),end-start,id LIMIT 1""",
                (repo, path, start, end),
            ).fetchone()
            if not row or row["id"] in matches:
                continue
            matches[row["id"]] = dict(
                row,
                start=start,
                end=end,
                role="http",
                score=1.0 if source_type(path) == "code" else 0.5,
                reasons=[f"HTTP {verb} /{'/'.join(parts)}"],
                matched_terms=terms,
            )
    counts = Counter()
    ranked = []
    for hit in matches.values():
        key = -hit["score"], hit["repo"]
        counts[key] += 1
        ranked.append((key[0], counts[key], hit["repo"], hit))
    return [entry[-1] for entry in sorted(ranked)[:limit]]
