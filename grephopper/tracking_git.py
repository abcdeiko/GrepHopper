"""Read Git refs and raw blobs without checking out or running project code."""

import os
import re
import select
import signal
import subprocess
from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path
from urllib.parse import unquote

from . import index

_NAME = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
_HOST = rf"(?:{_NAME}|\[[a-fA-F0-9:]+\])"
_SSH = rf"(?:{_NAME}@)?{_HOST}"
_URL = re.compile(
    rf"(?:(?:https://{_HOST}|ssh://{_SSH})(?::(?P<port>[0-9]{{1,5}}))?/"
    rf"|{_SSH}:/?)(?P<path>[A-Za-z0-9_./-]+)"
)
_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


class GitError(ValueError):
    """A diagnostic safe to report without the command, URL or Git stderr."""


@contextmanager
def _process(cwd, *args, protocol=""):
    # Keep credential helpers and the SSH agent, never inherit Git discovery,
    # tracing, protocol or command overrides from the caller.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_ASKPASS="/usr/bin/false",
        SSH_ASKPASS="/usr/bin/false",
        GCM_INTERACTIVE="never",
        GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=15",
        GIT_ALLOW_PROTOCOL=protocol,
    )
    if not protocol:
        # Object inspection must stay offline even in a partial clone.
        env.update(GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0")
    command = [
        "git",
        "--no-replace-objects",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        *args,
    ]
    try:
        with subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            start_new_session=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        ) as child:
            try:
                yield child
            finally:
                if child.poll() is None:
                    with suppress(ProcessLookupError):
                        os.killpg(child.pid, signal.SIGKILL)
    except subprocess.TimeoutExpired:
        raise GitError(f"Git {args[0]} timed out") from None
    except OSError:
        raise GitError(f"Cannot run Git {args[0]}") from None


def _git(cwd, *args, data=b"", protocol=""):
    with _process(cwd, *args, protocol=protocol) as child:
        out, _ = child.communicate(data, timeout=300 if args[0] == "fetch" else 60)
        if child.returncode:
            # stderr and exceptions from Git can include a rewritten credential URL.
            raise GitError(f"Git {args[0]} failed (exit {child.returncode})")
        return out


def _source(source, clone=None):
    if not source or source.startswith("-") or not source.isprintable():
        raise ValueError("Invalid Git source")
    match = _URL.fullmatch(source)
    if match:
        parts = match["path"].removesuffix("/").split("/")
        if 1 <= int(match["port"] or 1) <= 65535 and all(
            p not in ("", ".", "..") and not p.startswith("-") for p in parts
        ):
            return source.rstrip("/")
        raise ValueError("Invalid Git host, port or path")
    if source.startswith("file:///") and not re.search(r"[?#]", source):
        source = unquote(source[7:])
    elif ":" in source and not source.startswith(("/", "./", "../")):
        raise ValueError("Use SSH or HTTPS without embedded credentials")
    try:
        path = Path(source).expanduser()
        if clone is not None:
            path = clone / path
        path = path.resolve(strict=True)
        if path.is_dir() and str(path).isprintable():
            return path
    except (OSError, RuntimeError, ValueError):
        pass
    raise ValueError("Expected an existing Git repository or SSH/HTTPS URL")


def resolve(source: str, remote: str = "origin", *, storage=None) -> str:
    """Resolve the selected clone remote once, before persisting any address."""
    if not re.fullmatch(_NAME, remote):
        raise ValueError("Invalid remote name")
    path = _source(source)
    if isinstance(path, str):
        return path
    if storage is not None and storage.is_relative_to(path):
        raise ValueError("Keep tracking storage outside the Git repository")
    if (path / ".git").exists():
        # Git fetch uses the first URL. Read it before insteadOf rewrites.
        raw = _git(
            path,
            "config",
            "--local",
            "--no-includes",
            "--null",
            "--get-all",
            f"remote.{remote}.url",
        )
        try:
            url = raw.partition(b"\0")[0].decode()
        except UnicodeDecodeError:
            raise ValueError("Invalid remote URL") from None
        target = _source(url, path)
        if (
            isinstance(target, Path)
            and storage is not None
            and storage.is_relative_to(target)
        ):
            raise ValueError("Keep tracking storage outside the Git remote")
        return str(target)
    if (path / "HEAD").is_file() and _git(
        path, "rev-parse", "--is-bare-repository"
    ) == b"true\n":
        return str(path)
    raise ValueError(
        "Expected a Git clone with the selected remote or a bare repository"
    )


def _heads(raw):
    default, head_oid, heads = None, None, {}
    try:
        if raw and not raw.endswith(b"\n"):
            raise ValueError
        for line in raw.decode().split("\n")[:-1]:
            value, ref = line.split("\t")
            if value.startswith("ref: "):
                if ref == "HEAD" and value.startswith("ref: refs/heads/"):
                    default = value.removeprefix("ref: refs/heads/")
                continue
            if not _OID.fullmatch(value):
                raise ValueError
            if ref == "HEAD":
                head_oid = value
            elif ref.startswith("refs/heads/"):
                name = ref.removeprefix("refs/heads/")
                if not name or name in heads:
                    raise ValueError
                heads[name] = value
        if default is not None and (default not in heads or heads[default] != head_oid):
            raise ValueError
    except ValueError:
        raise GitError("Incomplete or invalid Git branch list") from None
    return default, heads


def fetch(bare: Path, url: str) -> tuple[str | None, dict[str, str]]:
    """Publish a complete listing only if all advertised tips were fetched."""
    if not (bare / "HEAD").exists():
        bare.mkdir(parents=True, exist_ok=True, mode=0o700)
        _git(bare, "init", "--bare", "--template=", ".")
    protocol = "file" if url.startswith("/") else "ssh:https"
    raw = _git(
        bare,
        "ls-remote",
        "--symref",
        "--",
        url,
        "HEAD",
        "refs/heads/*",
        protocol=protocol,
    )
    default, heads = _heads(raw)
    # Pin by object ID. Branch names may collide on case-insensitive filesystems
    # and a force-push between discovery and fetch must never relabel a snapshot.
    tips = set(heads.values())
    refs = _git(bare, "for-each-ref", "--format=%(objectname)", "refs/grephopper/")
    old = set(refs.decode().splitlines())
    if tips - old:
        specs = "".join(f"+{sha}:refs/grephopper/{sha}\n" for sha in sorted(tips - old))
        _git(
            bare,
            "fetch",
            "--atomic",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            "--stdin",
            "--",
            url,
            data=specs.encode(),
            protocol=protocol,
        )
    if old - tips:
        deletes = "".join(f"delete refs/grephopper/{sha}\n" for sha in sorted(old - tips))
        _git(bare, "update-ref", "--stdin", data=deletes.encode())
    return default, heads


def _read_blob(child, oid, size):
    child.stdin.write(f"{oid}\n".encode())
    header = f"{oid} blob {size}\n".encode()
    remaining = len(header) + size + 1
    data = bytearray()
    while remaining:
        if not select.select([child.stdout], [], [], 30)[0]:
            raise GitError("Git cat-file timed out")
        chunk = child.stdout.read(remaining)
        if not chunk:
            raise GitError("Incomplete Git blob")
        data.extend(chunk)
        if not header.startswith(data[: len(header)]):
            # A missing object has a shorter response, with no body to read.
            raise GitError("Git blob unavailable in this repository")
        remaining -= len(chunk)
    if not data.endswith(b"\n"):
        raise GitError("Invalid Git blob")
    return bytes(data[len(header) : -1])


def blobs(bare: Path, sha: str):
    """Yield (path, blob ID, read) with lazy reads valid during this iteration."""
    return _blobs(bare, sha, full_tree=True)


def local_blobs(root: Path, sha: str):
    """Read only the configured worktree subtree, with paths relative to root."""
    return _blobs(root, sha, full_tree=False)


def _blobs(root: Path, sha: str, *, full_tree: bool):
    if not _OID.fullmatch(sha):
        raise ValueError("Expected full Git commit ID")
    args = ("--full-tree", sha) if full_tree else (sha, "--", ".")
    tree = _git(root, "ls-tree", "-rzl", *args)
    with _process(root, "cat-file", "--batch") as child:
        for record in tree.split(b"\0"):
            if not record:
                continue
            meta, raw = record.split(b"\t", 1)
            mode, kind, oid, size = meta.decode().split()
            if mode not in ("100644", "100755") or kind != "blob":
                continue
            try:
                rel = raw.decode()
            except UnicodeDecodeError:
                continue
            path = Path(rel)
            if path.as_posix() != rel or not index.eligible(path):
                continue
            # ls-tree -l can succeed with size "BAD" for an absent object.
            if not size.isdecimal():
                raise GitError("Git blob unavailable in this repository")
            if 0 < int(size) <= index.MAX_BYTES:
                yield rel, oid, partial(_read_blob, child, oid, int(size))
