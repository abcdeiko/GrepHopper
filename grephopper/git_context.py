"""Read the Git state of one workspace root without modifying the checkout."""

import hashlib
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Snapshot:
    source: str
    branch: str | None = None
    head: str | None = None
    dirty: bool | None = None
    reason: str | None = None
    tracked: set[str] = field(default_factory=set)
    paths: set[str] = field(default_factory=set)
    blobs: dict[str, str] = field(default_factory=dict)
    fingerprint: bytes = b""


def _git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(LC_ALL="C", GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1")
    return subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "--no-replace-objects",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            *args,
        ],
        cwd=root,
        env=env,
        check=True,
        capture_output=True,
        timeout=90,
    ).stdout


def _disable_filters(root):
    # Even read-only status can invoke a checkout's clean/process commands.
    try:
        keys = _git(
            root,
            "config",
            "--name-only",
            "-z",
            "--get-regexp",
            r"^filter\..*\.(clean|process)$",
        )
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:  # no matching configuration
            return []
        raise
    args = []
    for key in set(keys.decode().rstrip("\0").split("\0")):
        name = key.rsplit(".", 1)[0]
        if "=" in name or "\n" in name:
            raise ValueError("Unsupported Git filter name")
        args.extend(("-c", key + "=", "-c", name + ".required=false"))
    return args


def _names(records, separator):
    for record in records.split(b"\0"):
        if not record:
            continue
        meta, raw = record.split(separator, 1)
        try:
            yield meta, raw.decode()
        except UnicodeDecodeError:
            continue


def _branch(root, name):
    if name != "(detached)":
        return name
    # A branch can literally be called "(detached)".
    try:
        ref = _git(root, "symbolic-ref", "--quiet", "HEAD")
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:
            return None
        raise
    return ref.decode().strip().removeprefix("refs/heads/")


def capture(root: str) -> Snapshot:
    """Collect paths relative to root, including when it is a Git subdirectory."""
    try:
        listing = _git(
            root, "ls-files", "-t", "-z", "--cached", "--others", "--exclude-standard"
        )
        status = _git(
            root,
            *_disable_filters(root),
            "status",
            "--porcelain=v2",
            "--branch",
            "--no-ahead-behind",
            "--no-renames",
            "--untracked-files=all",
            "--ignore-submodules=dirty",
            "-z",
            "--",
            ".",
        )
        # Ignore optional headers such as upstream, ahead/behind and stash.
        head = branch = None
        fingerprint = hashlib.sha256()
        dirty = False
        for row in status.split(b"\0"):
            if row.startswith(b"# branch.oid "):
                head = row.removeprefix(b"# branch.oid ").decode()
            elif row.startswith(b"# branch.head "):
                branch = row.removeprefix(b"# branch.head ").decode()
            elif row and not row.startswith(b"# "):
                dirty = True
                fingerprint.update(row)
                fingerprint.update(b"\0")
        if not head or not branch:
            raise ValueError("Missing Git branch headers")
        if head == "(initial)":
            head = None
        elif not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", head):
            raise ValueError("Unexpected Git commit ID")
        result = Snapshot(
            "worktree",
            _branch(root, branch),
            head,
            dirty,
            fingerprint=fingerprint.digest(),
        )
        for tag, path in _names(listing, b" "):
            result.paths.add(path)
            if tag != b"?":
                result.tracked.add(path)
        if head:
            tree = _git(root, "ls-tree", "-rz", head, "--", ".")
            for meta, path in _names(tree, b"\t"):
                _, kind, blob = meta.split()
                if kind == b"blob":
                    result.blobs[path] = blob.decode()
        return result
    except subprocess.CalledProcessError as exc:
        if (exc.stderr or b"").startswith(
            b"fatal: not a git repository (or any "
        ) and not any(
            (item / ".git").exists() for item in (Path(root), *Path(root).parents)
        ):
            return Snapshot("directory")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    # Never include Git diagnostics, which may contain absolute paths or secrets.
    return Snapshot("unknown", reason="Git state unavailable")
