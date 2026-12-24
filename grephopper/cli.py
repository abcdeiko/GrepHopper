"""One-shot and MCP access to local workspaces and published branch indexes."""

import argparse
import json
import os
import sys
from contextlib import closing
from functools import partial
from pathlib import Path

from . import (
    __version__,
    api,
    http_api,
    knowledge,
    mcp,
    research_model,
    revision_index,
    search,
)
from . import workspace as ws
from .scope import active_root


def _research_option(command, required):
    command.add_argument(
        "--research-model",
        choices=research_model.PROFILES,
        help=f"Requires {required}. Astra and Terra send questions and source excerpts to Codex.",
    )


def _tracking_commands(commands):
    track = commands.add_parser("track", help="Manage remote branch indexes")
    tasks = track.add_subparsers(dest="task", required=True)
    add = tasks.add_parser("add", help="Register and immediately sync a project")
    add.add_argument("project")
    add.add_argument("source", help="SSH or HTTPS URL without secrets, or local clone")
    add.add_argument("--remote", default="origin", help="Remote of the local clone")
    for option in ("--include", "--exclude"):
        add.add_argument(option, action="append", help="Branch glob. Repeatable.")
    watch = tasks.add_parser("watch", help="Sync all registered projects periodically")
    watch.add_argument(
        "--interval", type=float, default=300, help="Seconds (default 300)"
    )
    tasks.add_parser("status", help="Show watcher health and project status")
    for name, help_text in (
        ("branches", "List tracked branches and published SHAs"),
        ("sync", "Run a project update now"),
        ("remove", "Stop tracking a project"),
    ):
        tasks.add_parser(name, help=help_text).add_argument("project")


def parser():
    p = argparse.ArgumentParser(
        prog="grephopper",
        description="Local source research. Defaults to the current directory.",
    )
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument(
        "--root", action="append", help="Repository directory. Repeat for multi-repo."
    )
    p.add_argument(
        "--db",
        help="Explicit workspace SQLite path. Reopens stored roots when --root is omitted.",
    )
    p.add_argument(
        "--graph",
        choices=["native", "auto"],
        help=argparse.SUPPRESS,
    )
    p.add_argument(
        "--snapshot",
        action="store_true",
        help="Use last index without refreshing files",
    )
    p.add_argument(
        "--project",
        dest="projects",
        action="append",
        help="Read a tracked project. Repeat to allow several projects for serve.",
    )
    p.add_argument("--branch", help="Tracked branch (default remote HEAD)")
    commands = p.add_subparsers(dest="cmd", required=True)
    _tracking_commands(commands)
    index = commands.add_parser("index", help="Refresh the workspace")
    index.add_argument(
        "--prepare-search",
        action="store_true",
        help="Also build or update lexical search tables now, before the first query",
    )
    warm = commands.add_parser(
        "warm", help="Precompute local embedding vectors for indexed symbols"
    )
    amount = warm.add_mutually_exclusive_group()
    amount.add_argument(
        "--limit",
        type=int,
        default=1000,
        help="Maximum new vectors (1-10000, default 1000)",
    )
    amount.add_argument(
        "--all",
        dest="limit",
        action="store_const",
        const=None,
        help="Fill the initial number of missing vectors in batches, releasing the lock between them",
    )
    warm.add_argument(
        "--progress",
        action="store_true",
        help="Report coverage to stderr after each batch",
    )
    enrich = commands.add_parser(
        "enrich",
        help="Send excerpts to the configured model and cache generated search hints",
    )
    enrich.add_argument("--limit", type=int, default=10)
    enrich.add_argument("--path")
    http = commands.add_parser(
        "http", help="Serve the local read API over a private Unix socket"
    )
    http.add_argument("socket")
    server = commands.add_parser("serve", help="Serve MCP on stdin/stdout")
    server.add_argument(
        "--active-path",
        help="Default local search, context and grep to the root containing this file or directory",
    )
    for service in (server, http):
        service.add_argument(
            "--allow-revisions",
            action="store_true",
            help="Allow clients to read local Git history, including deleted code",
        )
    server.add_argument(
        "--allow-memory", action="store_true", help="Allow agents to create draft notes"
    )
    server.add_argument(
        "--allow-synthesis",
        action="store_true",
        help="Expose optional model synthesis to MCP clients",
    )
    _research_option(server, "--allow-synthesis")
    commands.add_parser(
        "verify", help="Approve a reviewed draft for retrieval"
    ).add_argument("id")
    for name in api.TOOLS:
        spec = api.schema(name, True, allow_revisions=True)
        cmd = commands.add_parser(name, help=spec["description"])
        if name in api.RESEARCH_TOOLS:
            _research_option(cmd, "--synthesize")
        for key, field in spec["inputSchema"]["properties"].items():
            if key == "sources":
                cmd.add_argument(
                    "--source",
                    dest="sources",
                    required=True,
                    action="append",
                    help="Relative path or JSON {path,repo,digest}. Repeatable.",
                )
                cmd.add_argument(
                    "--verified", action="store_true", help="Mark as personally checked"
                )
                continue
            arg = key if key in spec["inputSchema"]["required"] else "--" + key
            opts = {"default": argparse.SUPPRESS, "help": field.get("description")}
            # Keep the original positional path when reading by file.
            if name == "read" and key == "path":
                arg = key
                opts["nargs"] = "?"
            elif field["type"] == "array":
                opts["action"] = "append"
            elif field["type"] == "boolean":
                opts["action"] = "store_true"
            elif field["type"] == "integer":
                opts["type"] = int
            if "enum" in field:
                opts["choices"] = field["enum"]
            flags = [arg]
            if arg.startswith("--") and "_" in key:
                flags.append("--" + key.replace("_", "-"))
            cmd.add_argument(*flags, **opts)
    return p


def _tracked(cmd, projects, branch, opts):
    from . import tracking

    if cmd == "track":
        if projects or branch is not None:
            raise ValueError("track takes the project name as a positional argument")
        task = opts.pop("task")
        return getattr(tracking, task)(**opts)
    if not projects:
        raise ValueError("--branch requires --project")
    if cmd == "serve":
        if branch is not None or any(opts.values()):
            raise ValueError(
                "Project MCP is read-only. Select the branch per tool call."
            )
    elif cmd not in api.PROJECT_TOOLS or len(projects) != 1:
        raise ValueError("Use one --project with a read-only query or use serve")

    # Pin registrations so a different repository added under the same name
    # cannot inherit an already running server's permissions.
    allowed = {name: tracking.project_id(name) for name in projects}
    if cmd == "serve":
        return mcp.serve(partial(api.invoke_project, allowed), projects=allowed)
    if branch is not None:
        opts["branch"] = branch
    return api.invoke_project(allowed, cmd, opts)


def _workspace_roots(db, roots):
    stored = ws.setting(db, "roots")
    if not (stored or roots):
        raise ValueError("Workspace has no roots")
    if stored is not None and roots and stored != roots:
        raise ValueError("Workspace roots differ from --db")
    return stored or roots


_WARM_BATCH = 32


def _warm_batches(path, db, limit, progress):
    if limit is not None and not 1 <= limit <= 10000:
        raise ValueError("Prewarm limit must be in the range 1 through 10000")
    new = 0
    while True:
        batch = _WARM_BATCH if limit is None else min(_WARM_BATCH, limit - new)
        # Re-select missing documents from the current index under the same
        # lock as their writes. Another client may refresh between batches.
        with ws.locked(path), db:
            result = search.prewarm(db, limit=batch)
        pending = result["pending"]
        if pending and not result["new"]:
            raise ValueError("No embedding progress")
        if not new:
            initial = result["new"] + pending
            limit = initial if limit is None else min(limit, initial)
        new += result["new"]
        if progress:
            print(
                f"warm: covered={result['covered']}/{result['total']} new={new} pending={pending}",
                file=sys.stderr,
                flush=True,
            )
        if not pending or new >= limit:
            return dict(result, new=new)


def run(opts):
    cmd = opts.pop("cmd")
    profile = opts.pop("research_model", None)
    roots = opts.pop("root")
    explicit = opts.pop("db")
    graph = opts.pop("graph")
    snapshot = opts.pop("snapshot")
    projects = opts.pop("projects")
    branch = opts.pop("branch")
    if cmd == "track" or projects or branch is not None:
        if "revision" in opts or opts.get("allow_revisions"):
            raise ValueError("Use --branch to select a published project branch")
        if roots or explicit is not None or graph or snapshot or profile:
            raise ValueError(
                "Local workspace and research options cannot be used with tracking"
            )
        return _tracked(cmd, projects, branch, opts)
    if snapshot and "revision" in opts:
        raise ValueError("Choose either --snapshot or --revision")
    if profile is not None:
        required = "allow_synthesis" if cmd == "serve" else "synthesize"
        if not opts.get(required):
            raise ValueError(
                f"--research-model requires --{required.replace('_', '-')}"
            )
    selection = research_model.resolve(profile)
    if roots or not explicit:
        roots = ws.canonical(roots or ["."])
    path = Path(explicit).expanduser().resolve() if explicit else ws.default_path(roots)
    if not roots and not path.is_file():
        raise ValueError("Provide --root to initialize this --db")
    synthesis = opts.pop("allow_synthesis", False) if cmd == "serve" else cmd != "http"
    write = opts.pop("allow_memory", False)
    allow_revisions = opts.pop("allow_revisions", False)
    # A one-shot revision query needs no live index. An explicit existing
    # database still determines (and limits) the set of permitted roots.
    if "revision" in opts:
        if explicit and path.exists():
            with ws.open_snapshot(path) as db:
                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'"
                ).fetchone():
                    roots = _workspace_roots(db, roots)
                elif not roots:
                    raise ValueError("Workspace has no roots")
        with revision_index.Cache(roots) as cache:
            return api.invoke_revision(cache, roots, cmd, opts)
    with closing(ws.connect(path)) as db:
        roots = _workspace_roots(db, roots)
        if snapshot and (
            cmd
            in (
                "index",
                "verify",
                *api.WRITES,
                "review",
                "serve",
                "http",
                "enrich",
                "warm",
            )
            or not ws.setting(db, "roots")
        ):
            raise ValueError("--snapshot needs an existing index and a read-only query")

        if cmd == "warm":
            with ws.locked(path), db:
                ws.refresh(db, roots, graph)
                if opts["limit"] is not None and not opts["progress"]:
                    return search.prewarm(db, limit=opts["limit"])
            return _warm_batches(path, db, **opts)

        def call(name, args):
            if "revision" in args:
                if not allow_revisions:
                    raise ValueError("Local Git history is disabled")
                return api.invoke_revision(cache, roots, name, args)
            with ws.locked(path), db:
                if not snapshot:
                    stats = ws.refresh(db, roots, graph)
                if name == "index":
                    result = dict(database=str(path), roots=roots, sync=stats)
                    if args.get("prepare_search"):
                        result.update(search.prepare_search(db))
                    return result
                if name == "enrich":
                    return knowledge.enrich(db, **args)
                if name == "verify":
                    return ws.verify(db, **args)
                if name == "remember" and cmd != "serve":
                    verified = args.pop("verified", False)
                    args["sources"] = [
                        json.loads(s) if s.startswith("{") else {"path": s}
                        for s in args["sources"]
                    ]
                    api.validate(args, api.schema(name)["inputSchema"])
                    return ws.remember(db, **args, verified=verified)
                return api.invoke(db, name, args, synthesis, research_model=selection)

        with revision_index.Cache(roots) as cache:
            if cmd == "http":
                return http_api.serve(
                    opts["socket"], call, allow_revisions=allow_revisions
                )
            if cmd == "serve":
                active = opts.get("active_path")
                if active and active != "*":
                    active = active_root(
                        str(Path(active).expanduser().resolve()), roots
                    )
                return mcp.serve(
                    call,
                    write,
                    synthesis,
                    allow_revisions=allow_revisions,
                    active_path=active,
                    roots=roots,
                )
            return call(cmd, opts)


def main():
    os.umask(0o077)
    try:
        opts = vars(parser().parse_args())
        syncing = opts.get("task") in ("add", "sync")
        result = run(opts)
        if result is not None:
            print(json.dumps(result, ensure_ascii=False, indent=2))
            if syncing and (
                result.get("error") or any(b.get("error") for b in result["branches"])
            ):
                return 1
        return 0
    except (KeyboardInterrupt, BrokenPipeError):
        return 130
    except Exception as exc:
        print(f"grephopper: {exc}", file=sys.stderr)
        return 1
