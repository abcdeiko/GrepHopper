"""Shared file boundaries for literal, lexical, vector and graph retrieval."""

import re
from dataclasses import dataclass
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import PurePosixPath

from .index import DOCS

CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_LANGUAGES = {
    "python": ("py", "pyi"),
    "kotlin": ("kt", "kts"),
    "javascript": ("js", "jsx", "mjs", "cjs"),
    "typescript": ("ts", "tsx"),
    "rust": ("rs",),
    "c++": ("cpp", "cc", "hpp", "h"),
    "c#": ("cs",),
    "ruby": ("rb",),
    "markdown": ("md", "mdx"),
}
_TEST_PATH = re.compile(
    r"(?:^|[/_.-])(?:__tests__|(?:android|unit|integration|ui)?tests?|specs?)(?:[/_.-]|$)",
    re.I,
)
_QUOTES = str.maketrans({ch: " " for ch in """'"\x60‘’“”«»"""})
_COMPARE_COMMAND = re.compile(
    r"(?:(?:please|пожалуйста),?\s+)?(?:compare|сравни(?:те|ть)?)\s+\S", re.I
)


@lru_cache(maxsize=8192)
def source_type(path):
    if PurePosixPath(path).suffix.lower() in DOCS:
        return "docs"
    split = CAMEL_BOUNDARY.sub("_", path)
    return "tests" if _TEST_PATH.search(split) else "code"


def _matches(path, pattern):
    return fnmatchcase(path, pattern) or (
        pattern.startswith("**/") and fnmatchcase(path, pattern[3:])
    )


def _path_allowed(path, language, include, exclude, source):
    return (
        (not source or source_type(path) == source)
        and (
            not language
            or path.rpartition(".")[2].lower() in _LANGUAGES.get(language, (language,))
        )
        and (not include or _matches(path, include))
        and (not exclude or not _matches(path, exclude))
    )


@dataclass(frozen=True)
class Scope:
    roots: tuple[str, ...] | None
    language: str
    include: str
    exclude: str
    source: str

    def allows(self, repo, path):
        return (self.roots is None or repo in self.roots) and _path_allowed(
            path, self.language, self.include, self.exclude, self.source
        )


def make_scope(
    repo="", repos=None, language="", path_glob="", exclude_glob="", source=""
):
    if repo and repos is not None:
        raise ValueError(
            "Choose either repo or repos, or remove both to search all roots"
        )
    if source and source not in {"code", "tests", "docs"}:
        raise ValueError("Choose source from code, tests, docs")
    if language and not language.removeprefix(".").strip():
        raise ValueError("Specify a language or a file extension")
    if repo:
        repos = [repo]
    if repos is None and not any((language, path_glob, exclude_glob, source)):
        return None
    roots = None if repos is None else tuple(sorted(set(repos)))
    return Scope(
        roots, language.lower().removeprefix("."), path_glob, exclude_glob, source
    )


def active_root(path, roots):
    """Map a client-supplied path to the innermost known root, without opening it."""
    if not path or path == "*":
        return ""
    active = PurePosixPath(path)
    if not active.is_absolute() or ".." in active.parts or "\x00" in path:
        raise ValueError("Use a canonical absolute active_path or '*' for all roots")
    matches = (root for root in roots if active.is_relative_to(root))
    root = max(matches, key=len, default="")
    if not root:
        raise ValueError("active_path is outside the indexed roots")
    return root


def active_repo(db, path):
    if not path or path == "*":
        return ""
    # A legacy snapshot may have no Git observations. Its configured roots,
    # including empty subdirectories, still define the search boundaries.
    from .workspace import setting

    tables = {
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('settings','fc_repo_provenance')"
        )
    }
    roots = setting(db, "roots") if "settings" in tables else None
    if roots is not None:
        return active_root(path, roots)
    # Low-level indexes can be built with index.sync alone.
    source = "SELECT DISTINCT repo FROM files"
    if "fc_repo_provenance" in tables:
        source += " UNION SELECT repo FROM fc_repo_provenance"
    return active_root(path, (row[0] for row in db.execute(source)))


def comparison_request(query):
    """Recognize a direct command or a project pair with one optional subject."""
    if _COMPARE_COMMAND.match(query.lstrip()):
        return True
    # Both "symbol A vs B" and "A vs B symbol" are short comparisons.
    # The adjacent names must still resolve to distinct roots in named_roots.
    words = query.translate(_QUOTES).casefold().split()
    return len(words) in (3, 4) and any(
        word in ("vs", "vs.", "versus") for word in words[1:-1]
    )


def named_roots(db, query, *, comparison=False, require_pair=False):
    """Only unambiguous directory names in prose are repository hints."""
    query = query.strip().casefold()
    if not any(ch.isspace() for ch in query):
        return []
    names = {}
    for (root,) in db.execute("SELECT DISTINCT repo FROM files ORDER BY repo"):
        name = PurePosixPath(root).name.casefold()
        if len(name) > 1:
            names[name] = root if name not in names else None
    hints = []
    # Keep offsets intact so adjacent names can use different quote styles.
    plain = query.translate(_QUOTES) if comparison else query
    previous = None
    for token in re.finditer(r"[\w.-]+", query):
        word = token[0].strip(".")
        root = names.get(word)
        if not root:
            continue
        # "compare prices" stays local. In "compare prices in shop vs cart"
        # two unambiguous directory names explicitly form a comparison pair.
        if comparison:
            if (
                previous
                and previous[0] != root
                and re.fullmatch(
                    r"\s+(?:and|with|vs\.?|versus|и|с)\s+(?:(?:repo(?:sitory)?|репозитори\w*)\s+)?",
                    plain[previous[1] : token.start()],
                )
            ):
                hints.extend((previous[0], root))
            elif (
                _COMPARE_COMMAND.match(query)
                and re.search(r"\b(?:with|vs\.?|versus|с)\s+$", plain[: token.start()])
                and not plain[token.end() :].strip(" ?.!")
            ):
                # The client-supplied root supplies the other side.
                hints.append(root)
        previous = root, token.end()
        if require_pair:
            # With an active file a quoted name or a hyphen alone can
            # describe a value. Accept a standalone explicit repo label.
            if re.search(
                r"\b(?:repo(?:sitory)?|репозитори\w*)\s+$", plain[: token.start()]
            ):
                hints.append(root)
            continue
        # A plain noun such as "server" often describes the code. Require
        # a repository marker, a leading label or a distinctive spelling.
        if (
            re.search(r"[-_.]", word)
            or token.start() == 0
            or re.search(
                r"(?:\brepo(?:sitory)?|\bрепозитори\w*|[/\x60])\s*$",
                query[: token.start()],
            )
        ):
            hints.append(root)
    return list(dict.fromkeys(hints))


def sql_scope(db, scope, alias="d"):
    """Build the WHERE suffix before counting, scoring, expansion or paging."""
    if scope is None:
        return "", ()
    clauses = []
    args = ()
    if scope.roots is not None:
        if not scope.roots:
            return " AND 0", ()
        args = scope.roots
        marks = ",".join("?" for _ in args)
        clauses.append(f" AND {alias}.repo IN ({marks})")
    filters = scope.language, scope.include, scope.exclude, scope.source
    if any(filters):
        db.create_function("fc_path_allowed", 5, _path_allowed, deterministic=True)
        clauses.append(f" AND fc_path_allowed({alias}.path,?,?,?,?)")
        args += filters
    return "".join(clauses), args
