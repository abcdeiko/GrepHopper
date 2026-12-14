"""Conservative cross-repository HTTP hints. These are static hypotheses only."""

import ast
import re
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlsplit

from .lines import normalize_newlines

METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
PARAM = re.compile(r"(?:\{[\w.]+(?::\w+)?\}|:[\w]+|<(?:(?:\w+):)?\w+>|\$\{[\w.]+\})")
SCRIPT = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}


def init(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS route_evidence(
          src TEXT,dst TEXT,method TEXT,route TEXT,
          client_repo TEXT,client_path TEXT,client_line INTEGER,
          server_repo TEXT,server_path TEXT,server_line INTEGER,
          PRIMARY KEY(src,dst,method,route,client_line,server_line));
        CREATE TABLE IF NOT EXISTS fc_route_state(enabled INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS fc_route_sites(
          repo TEXT,path TEXT,role TEXT,method TEXT,template TEXT,symbol TEXT,line INTEGER,
          PRIMARY KEY(repo,path,role,method,template,symbol,line));
        CREATE TABLE IF NOT EXISTS fc_route_version(version INTEGER PRIMARY KEY);
    """)


def _path(raw):
    if not raw or len(raw) > 2048 or any(c.isspace() for c in raw):
        return None
    if raw.startswith(("${", "{")) and "}/" in raw:
        base, _, tail = raw.partition("}/")
        if not PARAM.fullmatch(base + "}"):
            return None
        raw = "/" + tail
    if not raw.startswith(("/", "https://", "http://")) or raw.startswith("//"):
        return None
    try:
        path = urlsplit(raw).path.rstrip("/")
    except ValueError:
        return None
    parts = []
    for part in path.split("/")[1:]:
        if PARAM.fullmatch(part):
            parts.append("{}")
        elif part not in {".", ".."} and re.fullmatch(r"[\w.~-]+", part):
            parts.append(part)
        else:
            return None
    return tuple(parts) if parts else None


def _literal(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            v.value if isinstance(v, ast.Constant) else "{value}" for v in node.values
        )
    return None


def _python(body):
    try:
        tree = ast.parse(body)
    except (SyntaxError, ValueError, RecursionError):
        return
    decorators = {
        id(d)
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        for d in n.decorator_list
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        owner = getattr(node.func.value, "id", "")
        verb = node.func.attr.upper()
        kwargs = {k.arg: k.value for k in node.keywords}
        role = "server" if id(node) in decorators else "client"
        if role == "client" and owner not in {
            "requests",
            "httpx",
            "client",
            "session",
            "http",
        }:
            continue
        raw = _literal(
            node.args[0]
            if node.args
            else kwargs.get("url" if role == "client" else "path")
        )
        methods = [verb]
        if role == "server" and verb in {"ROUTE", "API_ROUTE"}:
            spec = kwargs.get("methods")
            if spec is None:
                methods = ["GET"]
            elif isinstance(spec, (ast.List, ast.Tuple, ast.Set)):
                methods = [(_literal(v) or "").upper() for v in spec.elts]
            else:
                continue
        for method in methods:
            if method in METHODS:
                yield role, method, raw, node.lineno


_JS = re.compile(
    r"""//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\x60(?:\\.|[^\x60\\])*\x60|[\w$]+|[^\s]""",
    re.S,
)


def _string(token):
    if token and token[0] in "'\"\x60" and token[-1] == token[0] and "\\" not in token:
        return token[1:-1]
    return None


def _fetch_method(tokens, i):
    if tokens[i] == ")":
        return "GET"
    if tokens[i] != "," or tokens[i + 1] != "{":
        return None
    depth = 0
    method = "GET"
    for j in range(i + 1, min(i + 129, len(tokens) - 2)):
        token = tokens[j]
        if token in ("{", "[", "("):
            depth += 1
        elif token in ("}", "]", ")"):
            depth -= 1
            if depth == 0:
                return method
        elif depth == 1 and token == "." and tokens[j + 1] == ".":
            return None
        elif depth == 1 and (token == "method" or _string(token) == "method"):
            if tokens[j + 1] != ":" or tokens[j + 3] not in {",", "}"}:
                return None
            method = (_string(tokens[j + 2]) or "").upper()
    return None


def _javascript(body):
    body = normalize_newlines(body)
    tokens = []
    lines = []
    line = 1
    last = 0
    for m in _JS.finditer(body):
        line += body.count("\n", last, m.start())
        last = m.start()
        if not m[0].startswith(("//", "/*")):
            tokens.append(m[0])
            lines.append(line)
    tokens.extend([""] * 8)
    for i, line in enumerate(lines):
        owner = tokens[i]
        if owner == "fetch" and tokens[i + 1] == "(":
            method = _fetch_method(tokens, i + 3)
            if method in METHODS:
                yield "client", method, _string(tokens[i + 2]), line
            continue
        if (
            tokens[i + 1] != "."
            or tokens[i + 3] != "("
            or tokens[i + 5] not in {",", ")"}
        ):
            continue
        if owner in {"app", "router", "server", "fastify"} and tokens[i + 5] == ",":
            role = "server"
        elif owner in {"axios", "client", "http", "api"}:
            role = "client"
        else:
            continue
        method = tokens[i + 2].upper()
        if method in METHODS:
            yield role, method, _string(tokens[i + 4]), line


def _parse_sites(db, rows):
    for repo, path, body in rows:
        suffix = Path(path).suffix.lower()
        if suffix not in SCRIPT and suffix != ".py" or "/" not in body:
            continue
        parser = _python if suffix == ".py" else _javascript
        for role, method, raw, line in parser(body):
            parts = _path(raw)
            if not parts:
                continue
            row = db.execute(
                """SELECT id FROM symbols WHERE repo=? AND path=?
                AND start<=? AND end>=?
                ORDER BY kind IN ('file','chunk'),end-start,id LIMIT 1""",
                (repo, path, line, line),
            ).fetchone()
            if row:
                db.execute(
                    "INSERT OR IGNORE INTO fc_route_sites VALUES (?,?,?,?,?,?,?)",
                    (repo, path, role, method, "/".join(parts), row[0], line),
                )


def refresh(db, enabled, changed, paths=None):
    previous = db.execute("SELECT enabled FROM fc_route_state").fetchone()
    version = db.execute("SELECT version FROM fc_route_version").fetchone()
    same = previous and bool(previous[0]) == enabled and bool(version)
    if same and not changed:
        return
    db.execute("DELETE FROM edges WHERE kind='http_candidate'")
    db.execute("DELETE FROM route_evidence")
    db.execute("DELETE FROM fc_route_state")
    db.execute("INSERT INTO fc_route_state VALUES (?)", (int(enabled),))
    db.execute("INSERT OR IGNORE INTO fc_route_version VALUES (1)")
    if not same or paths is None:
        db.execute("DELETE FROM fc_route_sites")
        if enabled:
            suffixes = sorted(SCRIPT | {".py"})
            where = " OR ".join("lower(path) LIKE ?" for _ in suffixes)
            _parse_sites(
                db,
                db.execute(
                    "SELECT repo,path,body FROM files WHERE " + where,
                    ["%" + s for s in suffixes],
                ),
            )
    elif enabled:
        for key in paths:
            db.execute("DELETE FROM fc_route_sites WHERE repo=? AND path=?", key)
            _parse_sites(
                db,
                db.execute(
                    "SELECT repo,path,body FROM files WHERE repo=? AND path=?", key
                ),
            )
    if not enabled:
        return
    servers = defaultdict(list)
    literal_sites = defaultdict(list)
    clients = []
    for repo, path, role, method, template, symbol, line in db.execute(
        "SELECT * FROM fc_route_sites"
    ):
        parts = tuple(template.split("/"))
        site = (symbol, repo, path, line)
        if role == "server":
            candidate = parts, site
            servers[method, len(parts)].append(candidate)
            for position, part in enumerate(parts):
                literal_sites[method, len(parts), position, part].append(candidate)
        else:
            clients.append((method, parts, site))
    for method, path, client in clients:
        matches = []
        group = servers[method, len(path)]
        seeds = [
            literal_sites[method, len(path), position, part]
            + literal_sites[method, len(path), position, "{}"]
            for position, part in enumerate(path)
            if part != "{}"
        ]
        possible = min(seeds, key=len) if seeds else group
        for candidate, server in possible:
            if all(a == b or "{}" in (a, b) for a, b in zip(path, candidate)):
                matches.append((candidate, server))
                if len(matches) > 1:
                    break
        if len(matches) != 1:
            continue
        candidate, server = matches[0]
        if client[1] == server[1] or any(
            a == "{}" and b != "{}" for a, b in zip(path, candidate)
        ):
            continue
        db.execute(
            "INSERT OR IGNORE INTO route_evidence VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                client[0],
                server[0],
                method,
                "/" + "/".join(candidate),
                *client[1:],
                *server[1:],
            ),
        )
        db.execute(
            "INSERT OR IGNORE INTO edges VALUES (?,?,'http_candidate',0.45)",
            (client[0], server[0]),
        )
