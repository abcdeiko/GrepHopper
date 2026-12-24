"""Incremental source inventory, and portable static links."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import tempfile
from bisect import bisect_left, bisect_right
from contextlib import contextmanager
from functools import partial
from pathlib import Path

from . import git_context, go_symbols, js_symbols, provenance, routes
from .lines import normalize_newlines, physical_lines

MAX_BYTES = 1024 * 1024
_STAMP_VERSION = "v5:"
_MOBILE = {".swift", ".kt", ".kts"}
_PARSER_PREFIX = {
    **dict.fromkeys(_MOBILE, "mobile1:"),
    ".cs": "cs1:",
    ".go": "go1:",
    ".ts": "ts1:",
    ".tsx": "ts1:",
    ".rs": "rs2:",
}
DOCS = {".md", ".mdx", ".rst", ".adoc", ".txt"}
LANG = set(
    (
        ".py .pyi .swift .m .mm .h .hpp .c .cc .cpp .cs .java .kt .kts .go "
        ".rs .js .jsx .mjs .cjs .ts .tsx .vue .svelte .rb .php .scala .dart "
        ".sh .sql .proto .graphql .gql .lua .ex .exs .toml .yaml .yml"
    ).split()
)
SKIP = set(
    (
        "node_modules vendor pods carthage deriveddata build dist target "
        "__pycache__ venv coverage generated third_party"
    ).split()
)
PRIVATE = re.compile(
    r"(?:^|[._-])(?:secrets?|credentials?|passwords?|private[_-]?key|"
    r"tokens?|id_rsa|id_ed25519|service[_-]?account|kubeconfig|"
    r"googleService-info|google-services|generated|lock)(?:[._-]|$)"
    r"|\.(?:min|bundle)\.(?:[cm]?[jt]sx?|css)$",
    re.I,
)


class PublishedIndex(sqlite3.Connection):
    """Reader for a complete Git index whose source of truth is the stored blobs."""


class RevisionIndex(PublishedIndex):
    """Local Git snapshot with only lexical postings and the native graph."""


_EDGE_VIEW = """CREATE VIEW IF NOT EXISTS edge_evidence AS
    SELECT e.*, 'native' AS origin FROM edges e"""


def init(db: sqlite3.Connection):
    db.row_factory = sqlite3.Row
    provenance.init(db)
    routes.init(db)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS files(repo TEXT,path TEXT,digest TEXT,body TEXT,PRIMARY KEY(repo,path));
    CREATE TABLE IF NOT EXISTS symbols(id TEXT PRIMARY KEY,repo TEXT,path TEXT,name TEXT,
        kind TEXT,start INTEGER,end INTEGER,summary TEXT);
    CREATE INDEX IF NOT EXISTS sx_path ON symbols(repo,path);
    CREATE INDEX IF NOT EXISTS sx_name ON symbols(name);
    CREATE TABLE IF NOT EXISTS edges(src TEXT,dst TEXT,kind TEXT,confidence REAL,
        PRIMARY KEY(src,dst,kind));
    CREATE INDEX IF NOT EXISTS ex_dst ON edges(dst);
    CREATE TABLE IF NOT EXISTS fc_stat(repo TEXT,path TEXT,stamp TEXT,PRIMARY KEY(repo,path));
    CREATE TABLE IF NOT EXISTS fc_refs(src TEXT,name TEXT,kind TEXT,PRIMARY KEY(src,name,kind));
    CREATE INDEX IF NOT EXISTS fx_name ON fc_refs(name);
    CREATE TABLE IF NOT EXISTS fc_py_defs(id TEXT PRIMARY KEY,scope TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS fc_py_refs(src TEXT,name TEXT,kind TEXT,scope TEXT,
        PRIMARY KEY(src,name,kind,scope));
    CREATE TABLE IF NOT EXISTS fc_generation(id INTEGER PRIMARY KEY,revision INTEGER NOT NULL);
    INSERT OR IGNORE INTO fc_generation VALUES (1,0);
    """)
    db.execute(_EDGE_VIEW)
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fc_state'"
    ).fetchone():
        _upgrade_graph(db)


def _upgrade_graph(db):
    """Retire the old graph caches without discarding files or saved work."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        view = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='view' AND name='edge_evidence'"
        ).fetchone()
        # Only the previous view identifies its private pair of cache tables.
        match = re.search(r"\bLEFT JOIN (fc_[a-z0-9]+)_calls\b", view[0], re.I)
        if not match:
            return
        prefix = match[1]
        if db.execute("SELECT 1 FROM fc_state WHERE backend <> 'native'").fetchone():
            db.execute(
                f"DELETE FROM symbols WHERE id IN (SELECT id FROM {prefix}_symbols)"
            )
            _link(db)
            enabled = db.execute("SELECT enabled FROM fc_route_state").fetchone()
            routes.refresh(db, bool(enabled and enabled[0]), True)
            db.execute("UPDATE fc_generation SET revision=revision+1 WHERE id=1")
        db.execute("DROP VIEW edge_evidence")
        db.execute(_EDGE_VIEW)
        db.execute(f"DROP TABLE {prefix}_calls")
        db.execute(f"DROP TABLE {prefix}_symbols")
        db.execute("DROP TABLE fc_state")


def _git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", *args],
        cwd=root,
        env=env,
        check=False,
        capture_output=True,
        timeout=90,
    )


def _paths(root):
    # A disposable Git dir applies nested .gitignore rules even to a plain source tree.
    check = _git(root, "rev-parse", "--is-inside-work-tree")
    args = ["ls-files", "--others", "--cached", "--exclude-standard", "-z"]
    if check.stdout.strip() == b"true":
        listing = _git(root, *args)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            _git(root, "init", "--bare", "-q", tmp).check_returncode()
            listing = _git(root, "--git-dir=" + tmp, "--work-tree=" + root, *args)
    if listing.returncode:
        raise ValueError(f"Cannot list source files under {root}")
    for raw in sorted(set(listing.stdout.split(b"\0")) - {b""}):
        try:
            rel = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if eligible(Path(rel)):
            yield rel


def path_exclusion(path: Path) -> dict[str, str] | None:
    """Return the first built-in path rule, without inspecting the filesystem."""
    if path.is_absolute():
        return dict(source="builtin", rule="absolute_path")
    if path.suffix.lower() not in LANG | DOCS:
        return dict(source="builtin", rule="unsupported_extension")
    for depth, part in enumerate(path.parts):
        if part.startswith("."):
            return dict(source="builtin", rule="hidden_path")
        name = part.lower()
        # Nested out/ often contains outbound adapters and their tests.
        if depth == 0 and name == "out":
            return dict(source="builtin", rule="root_directory:out")
        if name in SKIP:
            return dict(source="builtin", rule=f"directory:{name}")
        if PRIVATE.search(part):
            return dict(source="builtin", rule="filtered_name")
    return None


def eligible(path):
    return path_exclusion(path) is None


def _read_file(path):
    with path.open("rb") as f:
        return f.read(MAX_BYTES + 1)


def _disk_files(root, paths=None):
    for rel in _paths(root) if paths is None else paths:
        path = Path(root, rel)
        try:
            st = path.lstat()
            if (
                stat.S_ISREG(st.st_mode)
                and 0 < st.st_size <= MAX_BYTES
                and path.resolve() == path
            ):
                stamp = f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"
                yield rel, stamp, partial(_read_file, path)
                continue
        except (FileNotFoundError, NotADirectoryError):
            pass
        yield rel, None, None


def _inventory(db, roots, candidates):
    old = {
        (r, p): (stamp, digest)
        for r, p, stamp, digest in db.execute(
            "SELECT repo,path,stamp,digest FROM files LEFT JOIN fc_stat USING(repo,path)"
        )
    }
    changes, skipped, reparse = {}, 0, False
    for root in roots:
        for rel, fingerprint, read in candidates[root]:
            key = (root, rel)
            if read is None:
                skipped += 1
                continue
            suffix = Path(rel).suffix.lower()
            prefix = _PARSER_PREFIX.get(suffix, "")
            revision = "fn1:" if suffix in routes.SCRIPT else ""
            version = prefix + revision + _STAMP_VERSION
            stamp = version + fingerprint
            if old.get(key, (None,))[0] == stamp:
                old.pop(key)
                continue
            try:
                raw = read()
                if not raw or len(raw) > MAX_BYTES or b"\0" in raw:
                    skipped += 1
                    continue
                body = raw.decode("utf8")
            except (FileNotFoundError, NotADirectoryError, UnicodeDecodeError):
                skipped += 1
                continue
            digest = hashlib.sha256(raw).hexdigest()
            db.execute("INSERT OR REPLACE INTO fc_stat VALUES (?,?,?)", (*key, stamp))
            prior, old_digest = old.pop(key, (None, None))
            old_parser = not (prior or "").startswith(version)
            if old_digest != digest or old_parser:
                changes[key] = (digest, body)
                # Parser-only upgrades can relink files with the current schema.
                previous_version = prior or ""
                if suffix == ".rs":
                    previous_version = previous_version.removeprefix("rs1:")
                elif suffix in routes.SCRIPT:
                    previous_version = previous_version.removeprefix(prefix)
                parser_upgrade = (
                    suffix in {".go", ".rs"}
                    or suffix in routes.SCRIPT
                    or suffix in _MOBILE
                ) and previous_version.startswith(_STAMP_VERSION)
                reparse |= old_digest is not None and old_parser and not parser_upgrade
    return changes, old, skipped, reparse


@contextmanager
def _capture_roots(roots):
    if len(roots) == 1:
        yield [(roots[0], git_context.capture(roots[0]))]
        return
    from concurrent.futures import ThreadPoolExecutor

    # Keep root order and join the workers even if verification stops early.
    with ThreadPoolExecutor(max_workers=4) as pool:
        yield zip(roots, pool.map(git_context.capture, roots), strict=True)


def _checkout_files(root):
    base = Path(root)
    for parent in (base, *base.parents):
        entry = parent / ".git"
        try:
            mode = entry.lstat().st_mode
        except FileNotFoundError:
            continue
        except OSError:
            return
        if stat.S_ISDIR(mode):
            gitdir = entry
        else:
            # Let Git resolve a linked worktree. Never parse a checkout's gitfile.
            yield entry
            try:
                raw = git_context._git(root, "rev-parse", "--absolute-git-dir")
            except (OSError, ValueError, subprocess.SubprocessError):
                return
            gitdir = Path(os.fsdecode(raw.removesuffix(b"\n")))
            if not gitdir.is_absolute():
                return
        yield gitdir / "HEAD"
        yield gitdir / "index"
        # A soft reset moves the branch without rewriting a symbolic HEAD.
        yield gitdir / "logs/HEAD"
        return


def _checkout_stamps(files):
    for path in files:
        try:
            st = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            yield path, None  # Detect creation of an unborn worktree's index.
        except OSError:
            continue  # Unavailable metadata must not invalidate a Git snapshot.
        else:
            yield (
                path,
                (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns),
            )


def _local_inventory(db, roots):
    # Verify both the checkout and the actual files: an already modified file
    # can change without a status delta.
    for _ in range(2):
        with _capture_roots(roots) as captures:
            snapshots = dict(captures)
        paths = {
            root: [p for p in sorted(snap.paths) if eligible(Path(p))]
            for root, snap in snapshots.items()
            if snap.source == "worktree"
        }
        stamps = {}

        def scan(root):
            for rel, stamp, read in _disk_files(root, paths.get(root)):
                if root in paths:
                    stamps[root, rel] = stamp
                yield rel, stamp, read

        # A late switch can add files or change the branch without modifying
        # any previously known path. Watch Git's own files across the wait.
        markers = {}
        if len(roots) > 1:
            files = (path for root in paths for path in _checkout_files(root))
            markers = dict(_checkout_stamps(files))
        result = _inventory(db, roots, {root: scan(root) for root in roots})
        with _capture_roots(roots) as captures:
            stable = all(snap == snapshots[root] for root, snap in captures)
        # A checkout can change a file in a fast root while we still wait
        # for another root's final Git status. Check stamps after joining.
        if (
            stable
            and all(
                stamps[root, rel] == stamp
                for root, names in paths.items()
                for rel, stamp, _read in _disk_files(root, names)
            )
            and all(markers[path] == stamp for path, stamp in _checkout_stamps(markers))
        ):
            return result, snapshots
        # Only fc_stat has been updated so far. Discard its new fingerprints
        # before retrying or an outdated body could look up to date.
        db.rollback()
    raise ValueError(
        "Checkout changed during indexing. Retry with a stable working tree."
    )


class _PythonRefs(set):
    def __init__(self, scope):
        super().__init__()
        self.scope = scope


def _imports(node, inherited, package):
    # Only trust unconditional imports with a single binding in this lexical scope.
    aliases = inherited.copy()
    bound = set()
    direct = set(node.body)
    stack = list(ast.iter_child_nodes(node))
    while stack:
        stmt = stack.pop()
        node_type = type(stmt)
        if node_type is ast.Name:
            if not isinstance(stmt.ctx, (ast.Store, ast.Del)):
                continue
            name = stmt.id
        elif node_type is ast.arg:
            name = stmt.arg
        elif node_type in (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef):
            name = stmt.name
        elif node_type in (ast.ImportFrom, ast.Import):
            prefix = []
            if node_type is ast.ImportFrom:
                if stmt.level:
                    depth = len(package) + 1 - stmt.level
                    prefix = list(package[:depth]) if depth >= 0 else ["!"]
                if stmt.module:
                    prefix.extend(stmt.module.split("."))
            for item in stmt.names:
                name = item.name
                if node_type is ast.Import and not item.asname:
                    name = name.split(".")[0]
                local = item.asname or name
                target = (node_type is ast.Import, (*prefix, *name.split(".")))
                aliases[local] = (
                    target if stmt in direct and local not in bound else None
                )
                bound.add(local)
            continue
        else:
            if stmt._fields and node_type is not ast.Constant:
                stack.extend(ast.iter_child_nodes(stmt))
            continue
        bound.add(name)
        if name in aliases:
            aliases[name] = None
    return aliases


def _python(body, path, *, on_call=None):
    tree = ast.parse(body)
    records = []
    package = Path(path).parent.parts
    stem = Path(path).stem
    module = ".".join(package if stem == "__init__" else (*package, stem))

    class Visitor(ast.NodeVisitor):
        scope = None
        aliases = _imports(tree, {}, package)
        receiver = None

        def definition(self, node):
            parent = self.scope
            aliases, receiver = self.aliases, self.receiver
            kind = (
                "class"
                if isinstance(node, ast.ClassDef)
                else ("method" if parent and parent[1] == "class" else "function")
            )
            first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            target = module if not parent else None
            self.receiver = None
            if kind != "class":
                self.aliases = _imports(node, aliases, package)
            if kind == "method":
                target = f"{path}#{parent[2]}"
                args = node.args.posonlyargs + node.args.args
                if args and args[0].arg in {"self", "cls"}:
                    self.receiver = args[0].arg
            self.scope = (
                node.name,
                kind,
                first,
                node.end_lineno,
                ast.get_docstring(node) or "",
                _PythonRefs(target),
            )
            records.append(self.scope)
            self.generic_visit(node)
            self.scope = parent
            self.aliases, self.receiver = aliases, receiver

        visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = definition

        def reference(self, node, kind):
            attrs = []
            while isinstance(node, ast.Attribute):
                attrs.append(node.attr)
                node = node.value
            root = node.id if isinstance(node, ast.Name) else None
            name = attrs[0] if attrs else root
            if not name:
                return
            scope = "*"
            if root == self.receiver and root and len(attrs) == 1:
                scope = self.scope[-1].scope
            elif root in self.aliases:
                binding = self.aliases[root]
                if binding:
                    is_module, qualified = binding
                    *parts, name = (*qualified, *reversed(attrs))
                    scope = "!" if is_module and not attrs else ".".join(parts)
                else:
                    scope = "!"
            elif attrs and kind == "calls":
                # Keep the name for history, without asserting a target for
                # a receiver whose type is unknown.
                scope = "!"
            self.scope[-1].add((name, kind, scope))
            return name, scope

        def visit_Call(self, node):
            if self.scope:
                binding = self.reference(node.func, "calls")
                if on_call and binding:
                    on_call(self.scope, node, *binding)
            self.generic_visit(node)

        def visit_Name(self, node):
            if self.scope and isinstance(node.ctx, ast.Load) and node.id[:1].isupper():
                self.reference(node, "references")

    Visitor().visit(tree)
    for *_, refs in records:
        refs.difference_update(
            [(n, "references", s) for n, k, s in refs if k == "calls"]
        )
    return records


_DECL = re.compile(r"""(?mx)
    ^[ \t]*(?:(?:public|private|internal|protected|static|open|final|export|default|async|
    override|abstract|sealed|suspend|mutating|inline|unsafe|pub|data|actorIsolation|fileprivate)\s+)*
    (?:
      (?P<type>class|struct|protocol|interface|enum|extension|actor|trait|object|type)\s+(?P<class>\w+)
     |(?:func(?:\s*\([^()]*\))?|function\*?|fun|fn|def)\s+(?P<func>\w+)
     |(?:const|let|var)\s+(?P<arrow>\w+)\s*=\s*(?:async\s*)?(?:function\b|[^;\n{}]*=>)
     |(?!(?:if|for|switch|while|return|catch|else|guard|throw|new)\b)
      (?:[\w<>\[\]*?:.,]+[ \t]+)*(?P<method>\w+)\s*\([^;{}\n]*\)\s*
      (?:throws\s+\w+\s*)?(?::[^;{}\n]+)?\{
    )""")
# Swift and Kotlin use explicit declaration keywords. Their trailing closures
# make a call like Widget(value) { ... } look exactly like a C-style method.
_MOBILE_DECL = re.compile(r"""(?mx)
    (?:^|(?<=[{;]))[ \t]*
    (?: @[\w.]+(?:\([^()\n]*\))?[ \t]+
       |(?:public|private|internal|protected|fileprivate|open|static|final|
          override|abstract|sealed|suspend|mutating|nonmutating|nonisolated|
          inline|data|indirect|required|convenience|optional|operator|infix|
          tailrec|external|actual|expect|annotation|value)\s+
    )*
    (?:
       (?:class\s+func|func|fun(?!\s+interface\b))\s+(?:<[^{}\n]+>\s*)?(?:\w+\.)*(?P<func>\w+)
      |(?P<type>enum\s+class|fun\s+interface|class(?!\s+(?:var|let|subscript)\b)|
          struct|protocol|interface|enum|extension|actor|object)\s+(?P<class>\w+)
      |(?P<method>init|constructor)[?!]?\s*(?=\()
    )""")
_MASK = re.compile(
    r"""//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\\n])*'|\x60(?:\\.|[^\x60\\])*\x60""",
    re.S,
)


_CS_MEMBER = re.compile(r"""(?mx)
    ^[ \t]*(?!(?:return|throw|yield|new|class|struct|interface|record|namespace)\b)
    (?:(?:public|private|protected|internal|static|virtual|override|sealed|async|
          required|readonly|unsafe|abstract|partial|new)\s+)*
    [\w.]+(?:<[^;{}()\n]+>)?[?\[\]]*\s+(?P<name>\w+)\s*
    (?:(?P<args>(?:<[^;{}()]+>)?\([^;{}()]*\))\s*=>|
       =>|\{(?=\s*(?:(?:private|protected|internal)\s+)*(?:get|set|init)\b))
""")


def _cs_members(clean, braces):
    delimiter = re.compile(r"[;{}]")
    for match in _CS_MEMBER.finditer(clean):
        end = match.end() - 1
        if clean[end] == "{":
            end = braces.get(end)
        else:
            # Skip nested lambda blocks and object initializers.
            pos = end + 1
            end = None
            while token := delimiter.search(clean, pos):
                pos = token.start()
                if clean[pos] == ";":
                    end = pos
                    break
                if pos not in braces:
                    break
                pos = braces[pos] + 1
        if end is not None:
            kind = "method" if match["args"] else "property"
            yield match.start(), match.end(), match["name"], kind, end


def _portable(body, suffix="", *, declaration_file=False):
    javascript = suffix in routes.SCRIPT
    rust = suffix == ".rs"
    mobile = suffix in _MOBILE

    def mask(span):
        value = span[0]
        blank = re.sub(r"[^\n]", " ", value)
        if (javascript or mobile) and value[:1] in {'"', "'", "`"}:
            # Keep literal endpoints for locating expression bodies.
            return "0" + blank[1:-1] + "0"
        return blank

    lexer = go_symbols.MASK if suffix == ".go" else _MASK
    source = normalize_newlines(body)
    clean = _rust_code(source) if rust else lexer.sub(mask, source)
    nl = [m.start() for m in re.finditer("\n", clean)]

    def line(offset):
        return 1 + bisect_right(nl, offset)

    stack, braces = [], {}
    for b in re.finditer("[{}]", clean):
        if b[0] == "{":
            stack.append(b.start())
        elif stack:
            braces[stack.pop()] = b.start()
    declared_arrows = (
        {start: (name, end) for name, start, end in js_symbols.arrows(clean)}
        if javascript
        else {}
    )
    arrow_starts = sorted(declared_arrows)
    declarations = []
    ts_methods = {}
    for match in (_MOBILE_DECL if mobile else _DECL).finditer(clean):
        if (suffix == ".go" and match["type"] != "type") or (
            rust and not match["type"]
        ):
            continue
        if mobile and match["method"]:
            constructor = "init" if suffix == ".swift" else "constructor"
            if match["method"] != constructor:
                continue
        name = match[match.lastgroup]
        start = match.start()
        declaration_start = start
        while clean[declaration_start : declaration_start + 1] in {" ", "\t"}:
            declaration_start += 1
        if javascript and match["arrow"]:
            position = bisect_left(arrow_starts, start)
            if position < len(arrow_starts) and arrow_starts[position] < match.end():
                continue
            if "=>" in match[0]:
                continue
        kind = (
            "class" if match["class"] else "method" if match["method"] else "function"
        )
        end = None
        if javascript and match["func"]:
            signature, end = js_symbols.function_ends(clean, match.end("func"), braces)
            if signature is not None and end is None:
                # Keep contracts in .d.ts without counting overloads as implementations.
                if not declaration_file:
                    continue
                end = signature
        if suffix in {".ts", ".tsx"} and match["type"] == "class":
            end, members = js_symbols.typescript_class(clean, match.end(), braces)
            ts_methods.update(members)
        if suffix in {".ts", ".tsx"} and kind == "method":
            known = ts_methods.get(declaration_start)
            if known and known[1] is not None:
                continue
            if match[0][:-1].rstrip().endswith(":"):
                # The first brace belongs to a return type. A method needs a body.
                _, end = js_symbols.function_ends(clean, match.end("method"), braces)
                if end is None:
                    continue
        declarations.append((declaration_start, match.end(), name, kind, end))
    for start, (name, end) in ts_methods.items():
        if end is not None:
            declarations.append((start, start + 1, name, "method", end))
    for start, (name, end) in declared_arrows.items():
        declarations.append((start, start + 1, name, "function", end - 1))
    body_starts = {}
    if suffix == ".go":
        for start, name, body_start, end in go_symbols.functions(clean):
            declarations.append((start, body_start + 1, name, "function", end))
            body_starts[start] = body_start
    if suffix == ".cs":
        declarations.extend(_cs_members(clean, braces))
    if rust:
        declarations.extend(
            (token.start(), token.end(), token["name"], "function", None)
            for token in _RUST_SCOPE_TOKEN.finditer(clean)
            if token["name"]
        )
    declarations.sort()
    records = []
    ranges = []
    for i, (start, header_end, name, kind, end) in enumerate(declarations):
        stop = declarations[i + 1][0] if i + 1 < len(declarations) else len(clean)
        if rust and kind == "function":
            terminator = _rust_function_terminator(clean, header_end, stop)
            end = max(header_end - 1, stop - 1)
            if terminator is not None:
                end = braces.get(terminator, terminator)
            body_starts[start] = terminator if terminator in braces else end + 1
        elif end is None:
            opening = clean.find("{", start, stop)
            end = braces.get(opening, max(header_end - 1, stop - 1))
            if mobile and opening < 0:
                # Bodyless protocol members and expression-bodied functions
                # must not extend into the next declaration or enclosing type.
                member = clean[start:stop].partition("}")[0]
                end = start + len(member.rstrip()) - 1
        if mobile:
            body_starts[start] = header_end
        records.append((name, kind, line(start), line(end), "", set()))
        ranges.append((start, end))
    active, pos = [], 0
    for call in re.finditer(r"\b([A-Za-z_]\w*)\s*\(", clean):
        while pos < len(ranges) and ranges[pos][0] <= call.start():
            active.append(pos)
            pos += 1
        while active and ranges[active[-1]][1] < call.start():
            active.pop()
        if (
            active
            and call.start() >= body_starts.get(ranges[active[-1]][0], 0)
            and records[active[-1]][0] != call[1]
            and not (
                mobile
                and call[1]
                in {"if", "for", "while", "when", "return", "catch", "private"}
            )
            and not (
                suffix == ".go" and call[1] in {"func", "if", "switch", "for", "return"}
            )
        ):
            records[active[-1]][-1].add((call[1], "calls"))
    return records


_RUST_ATTRIBUTE = re.compile(r'\s*#\[(?:[^\[\]"]|"(?:\\.|[^"\\])*")+\]\s*(?://.*)?')


def _rust_start(lines, start):
    while start > 1 and _RUST_ATTRIBUTE.fullmatch(lines[start - 2]):
        start -= 1
    return start


_RUST_LITERAL = re.compile(
    r"""//|/\*|(?<!\w)(?:b|c)?r(?P<hashes>#{0,255})"|"(?:\\.|[^"\\])*(?:"|\\?\Z)"""
    r"""|'(?:[^'\\\n]|\\(?:x[\da-fA-F]{2}|u\{[\da-fA-F_]+\}|[^\n]))'""",
    re.S,
)
_RUST_COMMENT = re.compile(r"/\*|\*/")
_RUST_IMPL = re.compile(r"(?:\A|(?<=[{};\]]))\s*(?:(?:unsafe|default)\s+)*impl\b\s*")
_RUST_HEADER_TOKEN = re.compile(r"->|\b(?:where|for)\b|[<>(){}\[\];=,]")
_RUST_NAME = r"[A-Za-z_]\w*"
_RUST_TYPE_PATH = re.compile(rf"\s*(?:::)?{_RUST_NAME}(?:\s*::\s*{_RUST_NAME})*\s*")
_RUST_PARAMETER = re.compile(rf"\s*(?:const\s+)?({_RUST_NAME})\b")
_RUST_SCOPE_TOKEN = re.compile(
    rf"""(?mx)
    (?:(?:\bmacro_rules\s*!\s*{_RUST_NAME}|\b{_RUST_NAME}\s*!)\s*
       (?P<macro>[\[({{]))
    |(?P<open>[\[({{])|(?P<close>[\])}}])
    |^[ \t]*(?:(?:pub(?:\s*\([^)]*\))?|async|const|unsafe|default|extern)\s+)*
       fn\s+(?P<name>[^\W\d]\w*)\b(?=\s*[<(])
    """
)
_RUST_DELIMITERS = {"<": ">", "(": ")", "[": "]", "{": "}"}


def _rust_code(source):
    """Mask Rust literals and comments while retaining source offsets."""
    pieces, pos = [], 0
    while match := _RUST_LITERAL.search(source, pos):
        pieces.append(source[pos : match.start()])
        end = match.end()
        if match[0] == "//":
            end = source.find("\n", end)
        elif match[0] == "/*":
            depth = 1
            for delimiter in _RUST_COMMENT.finditer(source, end):
                depth += 1 if delimiter[0] == "/*" else -1
                if depth == 0:
                    end = delimiter.end()
                    break
            else:
                end = -1
        elif match["hashes"] is not None:
            closing = '"' + match["hashes"]
            end = source.find(closing, end)
            if end >= 0:
                end += len(closing)
        if end < 0:
            end = len(source)
        pieces.append(re.sub(r"[^\n]", " ", source[match.start() : end]))
        pos = end
    pieces.append(source[pos:])
    return "".join(pieces)


def _rust_function_terminator(clean, start, stop):
    """Locate a body opening or a bodyless declaration's semicolon."""
    stack = []
    for token in _RUST_HEADER_TOKEN.finditer(clean, start, stop):
        value = token[0]
        if not stack and value in {"{", ";"}:
            return token.start()
        if value in "([{" or (value == "<" and (not stack or stack[-1] == ">")):
            stack.append(_RUST_DELIMITERS[value])
        elif stack and value == stack[-1]:
            stack.pop()


def _rust_impl_header(clean, start, stop):
    """Read a named self type and its body opening from an impl header."""
    stack, groups, parameters = [], {}, set()
    target, where, parameter = start, None, start + 1
    trait = None
    has_parameters = clean[start : start + 1] == "<"
    for token in _RUST_HEADER_TOKEN.finditer(clean, start, stop):
        pos, value = token.start(), token[0]
        if value == "{" and not stack:
            break
        if value in _RUST_DELIMITERS:
            stack.append((pos, _RUST_DELIMITERS[value]))
        elif value in ">)]}":
            if not stack or stack[-1][1] != value:
                return
            opening, _ = stack.pop()
            if not stack:
                groups[opening] = token.end()
                if opening == start:
                    target = token.end()
        elif not stack and value in {";", "="}:
            return
        elif not stack and where is None:
            if value == "where":
                where = pos
            elif value == "for":
                if trait is not None:
                    return
                trait, target = (target, pos), token.end()
        if has_parameters and (
            (value == "," and len(stack) == 1 and stack[0][0] == start)
            or (value == ">" and groups.get(start) == token.end())
        ):
            term = clean[parameter:pos].lstrip()
            if name := _RUST_PARAMETER.match(term):
                parameters.add(name[1])
            elif term and not term.startswith("'"):
                return
            parameter = token.end()
    else:
        return

    def named_type(first, last):
        path = _RUST_TYPE_PATH.match(clean, first, last)
        if not path:
            return
        end = path.end()
        if clean[end : end + 1] == "<":
            end = groups.get(end, end)
        if not clean[end:last].strip():
            return ".".join(re.findall(_RUST_NAME, path[0]))

    if trait is not None and not named_type(*trait):
        return
    owner = named_type(target, where if where is not None else pos)
    if owner and owner.split(".", 1)[0] not in parameters:
        return pos, owner


def _rust_impl_owners(lines):
    """Map indexed declaration and attribute lines to their direct impl owner."""
    clean = _rust_code("\n".join(lines))
    markers = list(_RUST_IMPL.finditer(clean))
    impls = {}
    for i, marker in enumerate(markers):
        # A malformed header must not rescan the following impl items.
        stop = markers[i + 1].start() if i + 1 < len(markers) else len(clean)
        if header := _rust_impl_header(clean, marker.end(), stop):
            pos, owner = header
            impls[pos] = owner
    if not impls:
        return {}
    newlines = [m.start() for m in re.finditer("\n", clean)]
    scopes, pending, stack = {}, {}, []
    macros = 0
    for token in _RUST_SCOPE_TOKEN.finditer(clean):
        opening = token["open"] or token["macro"]
        if opening:
            pos = token.start("open" if token["open"] else "macro")
            stack.append((pos, _RUST_DELIMITERS[opening], bool(token["macro"])))
            macros += bool(token["macro"])
        elif token["close"]:
            if not stack or stack[-1][1] != token["close"]:
                return {}
            pos, _, macro = stack.pop()
            macros -= macro
            # Keep members only after the enclosing impl closes.
            scopes.update(pending.pop(pos, ()))
        elif stack and not macros and (pos := stack[-1][0]) in impls:
            line = 1 + bisect_right(newlines, token.start())
            name = token["name"]
            members = pending.setdefault(pos, {})
            members[line, name] = members[_rust_start(lines, line), name] = impls[pos]
    return scopes


def _records(path, body, *, declaration_lines=None):
    lines = physical_lines(body)
    suffix = Path(path).suffix.lower()
    if suffix in DOCS:
        heads = [
            (i, s.lstrip("# ").strip())
            for i, s in enumerate(lines, 1)
            if re.match(r"^#{1,6}\s+\S", s)
        ]
        rows = [
            (
                name,
                "section",
                start,
                heads[i + 1][0] - 1 if i + 1 < len(heads) else len(lines),
                "",
                set(),
            )
            for i, (start, name) in enumerate(heads)
        ]
    elif suffix in {".py", ".pyi"}:
        try:
            rows = _python(body, path)
        except (SyntaxError, RecursionError, ValueError):
            rows = _portable(body, suffix)
    else:
        rows = _portable(
            body, suffix, declaration_file=str(path).lower().endswith(".d.ts")
        )
    covered = bytearray(len(lines))
    for name, kind, start, end, desc, refs in rows or [
        (Path(path).name, "file", 1, len(lines), "", set())
    ]:
        end = min(len(lines), end)
        summary = " ".join((lines[start - 1][:240] + " " + desc[:400]).split())
        if suffix == ".rs" and kind != "file":
            declaration = start
            start = _rust_start(lines, declaration)
            if declaration_lines is not None and start != declaration:
                declaration_lines[name, kind, start] = declaration
        yield name, kind, start, end, summary, refs
        # Match the retrieval index's per-symbol limits. Remaining lines need
        # their own searchable anchors, including imports and module constants.
        size = 0
        for i in range(start - 1, min(end, start + 599)):
            size += len(lines[i]) + (i != start - 1)
            if size > 24000:
                break
            covered[i] = 1
    i = 0
    while i < len(lines):
        if covered[i] or not lines[i].strip():
            i += 1
            continue
        first = i
        size = 0
        while i < len(lines) and not covered[i] and i - first < 60:
            if i > first and size + len(lines[i]) > 6000:
                break
            size += len(lines[i]) + 1
            i += 1
        yield (
            f"{Path(path).name} L{first + 1}",
            "chunk",
            first + 1,
            i,
            lines[first][:240].strip(),
            set(),
        )


def _add(db, repo, path, name, kind, start, end, summary, *, declaration=None):
    # Keep IDs and annotations stable when a span gains leading attributes.
    uid = hashlib.sha256(
        json.dumps([repo, path, name, kind, declaration or start]).encode()
    ).hexdigest()[:24]
    db.execute(
        "INSERT OR REPLACE INTO symbols VALUES (?,?,?,?,?,?,?,?)",
        (uid, repo, path, name, kind, start, end, summary),
    )
    return uid


def _drop(db, repo, path):
    for table, key in (("fc_refs", "src"), ("fc_py_refs", "src"), ("fc_py_defs", "id")):
        db.execute(
            f"DELETE FROM {table} WHERE {key} IN (SELECT id FROM symbols WHERE repo=? AND path=?)",
            (repo, path),
        )
    db.execute("DELETE FROM symbols WHERE repo=? AND path=?", (repo, path))


_DECLARATION = "kind NOT IN ('file','section','chunk')"


def _begin_relink(db):
    for table, columns in (
        ("fc_link_before", "id TEXT PRIMARY KEY, name TEXT NOT NULL, scope TEXT"),
        ("fc_link_sources", "id TEXT PRIMARY KEY"),
        ("fc_link_names", "name TEXT PRIMARY KEY"),
    ):
        db.execute(f"CREATE TEMP TABLE IF NOT EXISTS {table} ({columns})")
        db.execute(f"DELETE FROM temp.{table}")


def _remove_link_sources(db, key):
    db.execute(
        f"""INSERT INTO fc_link_before
        SELECT id,name,scope FROM symbols LEFT JOIN fc_py_defs USING(id)
        WHERE repo=? AND path=? AND {_DECLARATION}""",
        key,
    )
    db.execute(
        "DELETE FROM edges WHERE src IN (SELECT id FROM symbols WHERE repo=? AND path=?)",
        key,
    )


def _link(db, incremental=False):
    # Prefer the nearest unambiguous declaration. A same-name cross-repo link is
    # only a hypothesis, and never proof of a runtime call.
    refs = "SELECT src,name,kind FROM fc_refs"
    names = ""
    if incremental:
        # A Python declaration can move into a nested scope without changing ID.
        db.execute(f"""
            INSERT OR IGNORE INTO fc_link_names
            SELECT b.name FROM fc_link_before b LEFT JOIN symbols s ON s.id=b.id
            LEFT JOIN fc_py_defs d ON d.id=b.id
            WHERE s.id IS NULL OR b.scope IS NOT d.scope
            UNION ALL
            SELECT s.name FROM fc_link_sources c CROSS JOIN symbols s ON s.id=c.id
            WHERE {_DECLARATION} AND c.id NOT IN (SELECT id FROM fc_link_before)""")
        db.execute("""
            DELETE FROM edges WHERE kind IN ('calls','references') AND dst IN (
              SELECT s.id FROM fc_link_names n CROSS JOIN symbols s ON s.name=n.name
              UNION ALL
              SELECT id FROM fc_link_before WHERE name IN (SELECT name FROM fc_link_names)
            )""")
        refs = """
            SELECT r.src,r.name,r.kind
            FROM fc_link_names n CROSS JOIN fc_refs r ON r.name=n.name
            UNION ALL
            SELECT r.src,r.name,r.kind
            FROM fc_link_sources c CROSS JOIN fc_refs r ON r.src=c.id
            WHERE r.name NOT IN (SELECT name FROM fc_link_names)"""
        names = "AND name IN (SELECT name FROM refs)"
    else:
        db.execute("DELETE FROM edges")
    db.execute(f"""
        WITH raw_refs AS ({refs}), refs AS (
          SELECT r.*,coalesce(q.scope,'*') scope FROM raw_refs r
          LEFT JOIN fc_py_refs q USING(src,name,kind)
        ), defs AS (
          SELECT id,repo,path,name FROM symbols WHERE {_DECLARATION} {names}
        ), local_names AS (
          SELECT repo,path,name,min(id) id,count(*) n FROM defs GROUP BY repo,path,name
        ), repo_names AS (
          SELECT repo,name,min(id) id,sum(n) n FROM local_names GROUP BY repo,name
        ), all_names AS (
          SELECT name,min(id) id,sum(n) n FROM repo_names GROUP BY name
        ), scoped_names AS (
          SELECT repo,name,scope,min(id) id FROM defs JOIN fc_py_defs USING(id)
          WHERE scope IN (SELECT scope FROM refs WHERE scope NOT IN ('*','!'))
          GROUP BY repo,name,scope HAVING count(*)=1
        )
        INSERT OR REPLACE INTO edges
        SELECT r.src,coalesce(f.id,p.id,w.id),r.kind,
               CASE WHEN f.id IS NOT NULL THEN 0.83 WHEN p.id IS NOT NULL THEN 0.65 ELSE 0.32 END
        FROM refs r JOIN symbols a ON a.id=r.src
          JOIN all_names w ON w.name=r.name
          LEFT JOIN repo_names p ON p.name=r.name AND p.repo=a.repo
          LEFT JOIN local_names f ON f.name=r.name AND f.repo=a.repo AND f.path=a.path
        WHERE r.scope='*' AND coalesce(f.n,p.n,w.n)=1 AND r.src<>coalesce(f.id,p.id,w.id)
        UNION ALL
        SELECT r.src,d.id,r.kind,0.83 FROM refs r JOIN symbols a ON a.id=r.src
          JOIN scoped_names d ON d.repo=a.repo AND d.name=r.name AND d.scope=r.scope
        WHERE r.src<>d.id""")


def sync(
    db: sqlite3.Connection, roots: list[str], graph: str = "native", *, blobs=None
) -> dict:
    if graph not in {"auto", "native"}:
        raise ValueError("graph must be native or auto")
    roots = sorted({str(Path(r).expanduser().resolve(strict=True)) for r in roots})
    if not roots or not all(Path(r).is_dir() for r in roots):
        raise ValueError("Expected at least one directory")
    if blobs is not None and (len(roots) != 1 or graph != "native"):
        raise ValueError("A Git snapshot requires a single root and native graph")
    init(db)
    (generation,) = db.execute(
        "SELECT revision FROM fc_generation WHERE id=1"
    ).fetchone()
    with db:
        if blobs is None:
            inventory, snapshots = _local_inventory(db, roots)
        else:
            inventory = _inventory(db, roots, {roots[0]: blobs})
            snapshots = {}
        changes, removed, skipped, reparse = inventory
        rebuild = bool(changes or removed or not generation)
        incremental = rebuild and generation > 0 and not reparse
        if rebuild:
            if incremental:
                _begin_relink(db)
            db.execute("UPDATE fc_generation SET revision=revision+1 WHERE id=1")
            for key in removed:
                if incremental:
                    _remove_link_sources(db, key)
                _drop(db, *key)
                db.execute("DELETE FROM files WHERE repo=? AND path=?", key)
                db.execute("DELETE FROM fc_stat WHERE repo=? AND path=?", key)
            for key, (digest, body) in changes.items():
                if incremental:
                    _remove_link_sources(db, key)
                _drop(db, *key)
                db.execute(
                    "INSERT OR REPLACE INTO files VALUES (?,?,?,?)",
                    (*key, digest, body),
                )
                declaration_lines = {}
                for *record, refs in _records(
                    key[1], body, declaration_lines=declaration_lines
                ):
                    declaration = declaration_lines.get(tuple(record[:3]))
                    uid = _add(db, *key, *record, declaration=declaration)
                    if isinstance(refs, _PythonRefs):
                        if refs.scope is not None:
                            db.execute(
                                "INSERT INTO fc_py_defs VALUES (?,?)", (uid, refs.scope)
                            )
                        if any(scope != "*" for _, _, scope in refs):
                            db.executemany(
                                "INSERT INTO fc_py_refs VALUES (?,?,?,?)",
                                ((uid, *ref) for ref in refs),
                            )
                    db.executemany(
                        "INSERT OR IGNORE INTO fc_refs VALUES (?,?,?)",
                        ((uid, ref[0], ref[1]) for ref in refs),
                    )
                if incremental:
                    db.execute(
                        "INSERT INTO fc_link_sources SELECT id FROM symbols WHERE repo=? AND path=?",
                        key,
                    )
            _link(db, incremental=incremental)
        provenance.record(db, snapshots, changes, removed)
        routes.refresh(
            db,
            len(roots) > 1,
            rebuild,
            paths=(*removed, *changes) if incremental else None,
        )
    counts = dict(changed=len(changes), removed=len(removed), skipped=skipped)
    return sync_stats(db, counts)


def sync_stats(db, counts):
    """Report the current graph and the file counts from the last inventory."""
    return dict(
        backend="native",
        warning="",
        http_candidates=db.execute("SELECT count(*) FROM route_evidence").fetchone()[0],
        changed=counts.get("changed", 0),
        removed=counts.get("removed", 0),
        skipped=counts.get("skipped", 0),
        **{
            t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            for t in ("files", "symbols", "edges")
        },
    )
