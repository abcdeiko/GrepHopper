"""Shared, bounded tool contract for CLI and MCP."""

import inspect
from functools import cache, partial

from . import (
    features,
    flows,
    knowledge,
    memory,
    provenance,
    research,
    revisions,
    search,
)
from . import workspace as ws
from .index import PublishedIndex


def string(description, length=4096):
    return dict(type="string", minLength=1, maxLength=length, description=description)


def integer(low, high):
    return dict(type="integer", minimum=low, maximum=high)


def obj(props, required):
    return dict(
        type="object", properties=props, required=required, additionalProperties=False
    )


Q = string("Natural-language question or code identifier")
P = string("Exact repository-relative indexed path")
R = string("Absolute indexed repository root")
SCOPE = dict(
    repo=R,
    active_path=string(
        "Canonical absolute active file or root. Use '*' for all roots. "
        "Explicit repo/repos and comparisons take precedence. Working copy only."
    ),
    repos=dict(
        type="array",
        items=R,
        minItems=1,
        maxItems=50,
        description="Absolute indexed roots instead of repo. Repeat --repos in the CLI.",
    ),
    language=string("Restrict results to one language, e.g. kotlin or swift"),
    path_glob=string("Include matching repository-relative paths"),
    exclude_glob=string("Exclude matching repository-relative paths"),
    source=dict(type="string", enum=["code", "tests", "docs"]),
)
SEARCH_OPTIONS = dict(
    **SCOPE,
    intent=dict(
        type="string",
        default="auto",
        enum=["auto", "definition", "usages", "behavior", "tests", "compare"],
    ),
    diagnostics=dict(
        type="boolean", default=False, description="Include retrieval diagnostics"
    ),
    lexical=dict(
        type="boolean",
        default=False,
        description="Use text, graph and verified notes without model calls for this request.",
    ),
    behavioral=dict(
        type="boolean",
        default=False,
        description="Try implementation clues on descriptive queries and related call sites in explain mode.",
    ),
)
LIMIT = integer(1, 50)
DEPTH = integer(1, 5)
BUDGET = integer(256, 32000)
MODE = dict(
    type="string",
    enum=[
        "explain",
        "implementation",
        "review",
        "impact",
        "research",
        "debug",
        "refactor",
        "planning",
    ],
)
REF = obj(
    dict(path=P, repo=R, digest=string("Optional expected source digest")), ["path"]
)
SOURCES = dict(type="array", items=REF, minItems=1, maxItems=30)
WRITES = frozenset({"remember", "save_research"})
RESEARCH_TOOLS = frozenset({"research", "save_research"})
REVISION_TOOLS = frozenset({"grep", "read", "search", "get_context"})
PROVENANCE_TOOLS = REVISION_TOOLS | {"overview"}
GRAPH_FILE_GROUPS = {
    "trace": ("nodes",),
    "impact": ("changed", "affected", "candidate_tests", "candidates"),
}

# A separate, closed set. Adding a local tool must never expose it to a
# tracked-project server (in particular, review reads from the filesystem).
PROJECT_TOOLS = (
    "list_branches",
    "search",
    "get_context",
    "read",
    "grep",
    "overview",
    "trace",
    "impact",
    "flow",
    "path_between",
)


TOOLS = {
    "flow": (
        flows.flow,
        "Follow candidate call branches from an exact symbol ID or name, including HTTP source locations across repositories.",
        dict(entry=Q, depth=integer(0, 8), limit=integer(1, 80), repo=R),
    ),
    "feature_map": (
        features.feature_map,
        "Browse inferred modules. Set semantic=true with a question to rank groups by relevant code.",
        dict(
            query=Q,
            limit=LIMIT,
            offset=integer(0, 100000000),
            semantic=dict(type="boolean"),
        ),
    ),
    "feature": (
        features.feature,
        "Inspect one inferred group, entry points, dependencies and supporting source.",
        dict(id=Q, limit=LIMIT),
    ),
    "memory_detail": (
        memory.detail,
        "Read a saved note or research report by ID, including historical citations and freshness.",
        dict(id=Q),
    ),
    "save_research": (
        memory.capture,
        "Reuse matching research or save new evidence as a draft. Set force to recompute. Use memory_detail to reopen by ID.",
        dict(
            query=Q,
            budget=BUDGET,
            synthesize=dict(type="boolean"),
            force=dict(type="boolean"),
        ),
    ),
    "routes": (
        ws.routes,
        "List candidate HTTP links between repositories, optionally filtering by route substring.",
        dict(query=Q, limit=LIMIT, offset=integer(0, 100000000)),
    ),
    "grep": (
        ws.grep,
        "Find literal case-sensitive text in indexed lines, including punctuation.",
        dict(
            query=Q,
            limit=dict(LIMIT, default=20),
            offset=dict(integer(0, 100000000), default=0),
            whole_identifier=dict(
                type="boolean",
                default=False,
                description="Require identifier boundaries on both sides of the match",
            ),
            **SCOPE,
        ),
    ),
    "topics": (
        knowledge.topics,
        "Browse generated domain labels and source citations.",
        dict(limit=LIMIT, offset=integer(0, 100000000)),
    ),
    "path_between": (
        knowledge.path_between,
        "Find a directed static path between two exact symbol IDs from search.",
        dict(src=Q, dst=Q, depth=integer(1, 20)),
    ),
    "overview": (
        ws.overview,
        "Map repositories, symbol counts, frequent references and index health.",
        {},
    ),
    "search": (
        search.search,
        "Rank matching symbols across indexed repositories. Read source before relying on matches.",
        dict(
            query=Q,
            limit=dict(LIMIT, default=10),
            fast=dict(
                type="boolean",
                default=False,
                description="For intent=definition and limit=1, allow an unambiguous exact name "
                "to skip full ranking and model calls. Score reflects the identifier only.",
            ),
            **SEARCH_OPTIONS,
        ),
    ),
    "get_context": (
        search.context,
        "Collect cited code and verified memory for a task under an estimated token budget.",
        dict(
            query=Q,
            budget=BUDGET,
            mode=MODE,
            compact=dict(
                type="boolean",
                default=False,
                description="Share file metadata. Resolve evidence[i].file in the zero-based files array.",
            ),
            adaptive=dict(
                type="boolean",
                default=False,
                description="Use 3000 tokens for named lookups or 4500 for descriptions unless budget is explicit.",
            ),
            assess=dict(
                type="boolean",
                default=False,
                description="Flag missing conditions or possible counterevidence in visible excerpts. "
                "Unverified means no conclusion. evidence_index starts at 0, line at 1.",
            ),
            **SEARCH_OPTIONS,
        ),
    ),
    "read": (
        ws.read,
        "Read by path or symbol_id from search. Lines are inclusive, up to 300. "
        "Defaults to 100 lines by path or the symbol's span. Continue at next_start.",
        dict(
            path=P,
            symbol_id=string("Exact symbol ID instead of path"),
            repo=R,
            start=integer(1, 100000000),
            end=integer(1, 100000000),
        ),
    ),
    "trace": (
        research.trace,
        "Follow possible static relationships from matching symbols.",
        dict(query=Q, depth=DEPTH),
    ),
    "impact": (
        research.impact,
        "Find possible consumers and affected tests.",
        dict(query=Q, depth=DEPTH),
    ),
    "review": (
        research.review,
        "Inspect local Git changes against a revision and find related code and tests.",
        dict(
            base=string("Git revision, defaults to HEAD", 256),
            synthesize=dict(type="boolean"),
        ),
    ),
    "research": (
        research.research,
        "Build a multi-step cited report. Optional model synthesis requires explicit server opt-in.",
        dict(query=Q, budget=BUDGET, synthesize=dict(type="boolean")),
    ),
    "memory": (
        ws.memory,
        "List sourced workspace notes, including draft and stale records. Filter by title or preview substring.",
        dict(query=Q, limit=LIMIT, offset=integer(0, 100000000)),
    ),
    "remember": (
        ws.remember,
        "Save a sourced draft note. Human verification is separate.",
        dict(
            title=string("Short title", 256),
            body=string("Knowledge to retain", 12000),
            sources=SOURCES,
        ),
    ),
}


def schema(name, synthesis=False, *, projects=None, allow_revisions=False):
    if projects is not None:
        return _project_schema(name, projects)
    fn, desc, props = TOOLS[name]
    if name == "overview":
        desc += " Each root includes indexed provenance (source, branch, head, dirty)."
    elif name in GRAPH_FILE_GROUPS:
        desc += (
            " Look up each record's repo and path in provenance_by_file[repo][path] "
            "for the indexed version and file_state relative to head."
        )
    elif name in PROVENANCE_TOOLS:
        desc += (
            " Check provenance on each source file. head is the base commit and "
            "file_state describes the indexed bytes relative to it."
        )
    props = props.copy()
    if not synthesis:
        props.pop("synthesize", None)
    params = inspect.signature(fn).parameters
    required = [k for k in props if params[k].default is inspect.Parameter.empty]
    if allow_revisions and name in REVISION_TOOLS:
        props["revision"] = string(
            "One local HEAD, exact branch, tag or full commit SHA. Choose one repo. "
            "Pass the returned sha as revision for subsequent reads and pages.",
            256,
        )
        desc += (
            " With revision, returns {repo, revision, sha, result} from committed "
            "files only (native graph, no models or notes). Omit for local changes."
        )
    inputs = obj(props, required)
    if name == "read":
        inputs["oneOf"] = [{"required": ["path"]}, {"required": ["symbol_id"]}]
    return dict(
        name=name,
        description=desc,
        inputSchema=inputs,
        annotations=dict(
            readOnlyHint=name not in WRITES,
            openWorldHint=False
            if name in ("read", "memory", "overview", "remember")
            else True,
        ),
    )


def _project_schema(name, projects):
    if not projects or name not in PROJECT_TOOLS:
        raise ValueError("Expected a read-only project tool")
    if name == "list_branches":
        spec = dict(
            name=name,
            description=(
                "List tracked branches, the default branch, detected and published "
                "SHAs and index status. Pass next_offset as offset for the next page."
            ),
            inputSchema=obj(dict(limit=LIMIT, offset=integer(0, 100000000)), []),
            annotations=dict(readOnlyHint=True, openWorldHint=False),
        )
    else:
        spec = schema(name)
        spec["inputSchema"]["properties"].pop("active_path", None)
        spec["description"] = TOOLS[name][1] + (
            " Returns the published project, branch, SHA, status and result."
        )
        spec["inputSchema"]["properties"]["branch"] = string(
            "Exact branch name from list_branches. Omit for the remote default."
        )
    inputs = spec["inputSchema"]
    inputs["properties"]["project"] = dict(
        string("Project allowed by this server"), enum=list(projects)
    )
    if len(projects) > 1:
        inputs["required"].append("project")
    return spec


def invoke_project(projects, name, args):
    """Resolve the current publication on every call, scoped to a registration."""
    from . import tracking

    validate(args, schema(name, projects=projects)["inputSchema"])
    args = args.copy()
    project = args.pop("project", next(iter(projects)))
    expected_id = projects[project]
    if name == "list_branches":
        info = tracking.branches(project, expected_id=expected_id)
        offset = args.get("offset", 0)
        end = offset + args.get("limit", 50)
        branches = info["branches"]
        return dict(
            project=project,
            default_branch=info["default_branch"],
            error=info.get("error"),
            branches=branches[offset:end],
            next_offset=end if end < len(branches) else None,
        )
    branch = args.pop("branch", None)
    with tracking.snapshot(project, branch, expected_id=expected_id) as (db, meta):
        if name == "get_context":
            # As for a pinned local revision, the public response includes
            # the version metadata, even if the client requests compact files.
            return dict(meta, result=search.context(db, **args, _envelope=meta))
        return dict(meta, result=invoke(db, name, args))


def validate(value, schema, field="value"):
    kind = schema["type"]
    typ = {
        "object": dict,
        "array": list,
        "string": str,
        "integer": int,
        "boolean": bool,
    }[kind]
    if type(value) is not typ:
        raise ValueError("Expected " + kind)
    if kind == "object":
        extra = value.keys() - schema["properties"].keys()
        missing = set(schema["required"]) - value.keys()
        if extra or missing:
            raise ValueError(
                f"Unexpected arguments {sorted(extra)}, missing {sorted(missing)}"
            )
        if "oneOf" in schema:
            choices = [item["required"][0] for item in schema["oneOf"]]
            if sum(key in value for key in choices) != 1:
                raise ValueError("Provide exactly one of " + ", ".join(choices))
        for key, item in value.items():
            validate(item, schema["properties"][key], key)
    if kind == "array":
        if not schema["minItems"] <= len(value) <= schema["maxItems"]:
            raise ValueError("Invalid list length")
        for item in value:
            validate(item, schema["items"])
    if kind == "integer" and not schema["minimum"] <= value <= schema["maximum"]:
        low, high = schema["minimum"], schema["maximum"]
        raise ValueError(
            f"Expected {low}..{high}, got {field}={value}. "
            f"Retry with {field}={min(high, max(low, value))}"
        )
    if kind == "string" and not schema.get("minLength", 0) <= len(value) <= schema.get(
        "maxLength", 4096
    ):
        raise ValueError("Invalid string length")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError("Expected one of " + str(schema["enum"]))


def invoke_revision(cache, roots, name, args):
    """Dispatch only the explicit, read-only subset to a pinned Git snapshot."""
    if name not in REVISION_TOOLS or "revision" not in args:
        raise ValueError("Expected a revision query")
    validate(args, schema(name, allow_revisions=True)["inputSchema"])
    args = args.copy()
    revision = args.pop("revision")
    if "active_path" in args:
        raise ValueError("Use repo instead of active_path with revision")
    root = revisions.select_root(
        roots, repo=args.get("repo", ""), repos=args.get("repos")
    )
    with cache.snapshot(root, revision) as (db, sha):
        meta = dict(repo=root, revision=revision, sha=sha)
        if name == "get_context":
            args["_envelope"] = meta
        return dict(meta, result=TOOLS[name][0](db, **args))


def invoke(db, name, args, synthesis=False, *, research_model=None):
    validate(args, schema(name, synthesis)["inputSchema"])
    if name in PROVENANCE_TOOLS and not isinstance(db, PublishedIndex):
        # Scope the cache to one tool call. A refresh can change HEAD without
        # changing any file digests. Published projects carry their own SHA.
        lookup = cache(partial(provenance.lookup, db))
        return TOOLS[name][0](db, **args, _provenance=lookup)
    # Only the process owner can select a profile. It is never a tool argument.
    if name in RESEARCH_TOOLS and args.get("synthesize") and research_model is not None:
        return TOOLS[name][0](db, **args, research_model=research_model)
    result = TOOLS[name][0](db, **args)
    if name in GRAPH_FILE_GROUPS and not isinstance(db, PublishedIndex):
        # A file can appear in several nodes and in more than one impact group.
        by_file = {}
        for group in GRAPH_FILE_GROUPS[name]:
            for record in result[group]:
                repo, path = record["repo"], record["path"]
                files = by_file.setdefault(repo, {})
                if path not in files:
                    files[path] = provenance.lookup(db, repo, path)
        result["provenance_by_file"] = by_file
    return result
