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


def named_roots(db, query):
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
    for token in re.finditer(r"[\w.-]+", query):
        word = token[0].strip(".")
        root = names.get(word)
        # A plain noun such as "server" often describes the code. Require
        # a repository marker, a leading label or a distinctive spelling.
        if root and (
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
