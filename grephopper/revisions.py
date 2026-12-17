"""Select one configured worktree and pin a local revision before reading it."""

import re
import subprocess
from pathlib import Path

from . import git_context

_PREFIXES = ("refs/heads/", "refs/tags/", "refs/remotes/")
_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def select_root(roots, *, repo="", repos=None) -> str:
    """Only configured roots are eligible, even if a different path exists."""
    if repos is not None:
        if repo or len(repos) != 1:
            raise ValueError(
                "A revision requires exactly one repo or one item in repos"
            )
        repo = repos[0]
    elif not repo:
        if len(roots) != 1:
            raise ValueError("Specify one configured repo for this revision")
        repo = roots[0]
    if repo not in roots:
        raise ValueError("Choose a repo from the configured workspace roots")
    # A long-lived server may outlive the originally configured directory.
    try:
        if str(Path(repo).resolve(strict=True)) == repo and Path(repo).is_dir():
            return repo
    except (OSError, RuntimeError):
        pass
    raise ValueError("The configured revision root changed or is unavailable")


def _ref_oid(root, name):
    if name == "HEAD":
        return git_context._git(root, "show-ref", "--verify", "--hash", "HEAD").strip()
    if name.startswith("refs/"):
        if not name.startswith(_PREFIXES):
            raise ValueError("Use refs/heads/, refs/tags/ or refs/remotes/")
        names = [name]
    else:
        names = [prefix + name for prefix in _PREFIXES]
    # show-ref matches suffixes. Compare the entire ref name, and count
    # matches even when two refs point to the same commit.
    raw = git_context._git(root, "show-ref", "--", *names)
    expected = {ref.encode() for ref in names}
    matches = [
        oid for oid, ref in map(bytes.split, raw.splitlines()) if ref in expected
    ]
    if not matches:
        raise ValueError("Unknown Git revision. Check the exact local ref name")
    if len(matches) > 1:
        raise ValueError(
            "Ambiguous Git revision. Specify refs/heads/, refs/tags/ or refs/remotes/"
        )
    return matches[0]


def resolve(root: str, revision: str) -> str:
    """Resolve a ref once. Git never interprets user text as a revision expression."""
    if (
        not isinstance(revision, str)
        or not 1 <= len(revision) <= 256
        or revision.startswith("-")
        or "\0" in revision
    ):
        raise ValueError("Invalid Git revision")
    try:
        info = git_context._git(
            root, "rev-parse", "--is-inside-work-tree", "--show-object-format"
        )
        if info not in (b"true\nsha1\n", b"true\nsha256\n"):
            raise ValueError("A revision requires a local Git worktree")
        direct = _OID.fullmatch(revision.lower())
        oid = revision.lower() if direct else _ref_oid(root, revision).decode("ascii")
        if not _OID.fullmatch(oid) or len(oid) != (40 if b"sha1" in info else 64):
            raise ValueError("Expected a full SHA matching the Git object format")
        # Peel annotated tags only after capturing the object ID. A branch
        # moving between these calls cannot redirect the selected tree.
        sha = (
            git_context._git(
                root, "rev-parse", "--verify", "--end-of-options", oid + "^{commit}"
            )
            .strip()
            .decode("ascii")
        )
        if not _OID.fullmatch(sha) or (direct and sha != oid):
            raise ValueError("Expected the full SHA of a commit")
        return sha
    except subprocess.TimeoutExpired:
        raise ValueError("Git revision lookup timed out") from None
    except (OSError, UnicodeError, subprocess.CalledProcessError):
        raise ValueError(
            "Git revision unavailable. Check the worktree and use HEAD, an exact "
            "local branch, a tag or a full commit SHA"
        ) from None
