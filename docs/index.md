# Index coverage and freshness

GrepHopper needs Git on PATH. By default it reads the current working tree, including uncommitted edits and untracked files visible to Git. It does not check out revisions or run project builds. Separate worktree roots use distinct identities. For a plain directory, a disposable Git directory applies nested ignore rules. Tracked files remain visible under Git's normal ignore semantics.

The extension allowlist in `grephopper/index.py` includes common source languages, Markdown, plain text, YAML and TOML. The scanner skips hidden paths, common vendor and generated directories, selected sensitive filenames, symlinks, binary or invalid UTF-8 data, empty files and files over 1 MiB. Submodules should be supplied separately. The skip counter covers candidates rejected during file inspection, excluding earlier path filters. Name filters cannot reliably detect credentials embedded in otherwise ordinary code. Only index trusted trees suitable for storage in the local SQLite cache.

Each refresh checks the file list, inode, size and nanosecond modification/change times. New or changed candidates are hashed with SHA-256 over raw bytes. Only changed content is reparsed, deleted paths are removed and unchanged symbols retain IDs. GrepHopper relinks changed symbols and names whose definitions appear, disappear or become ambiguous. Unchanged callers of those names are included. Parser upgrades can rebuild the graph. Concurrent edits can require another refresh.

### Nested output directories

The built-in `out/` exclusion applies only at the top level of each configured root, ignoring case. With `--root src`, `adapters/out/store.go` is eligible. With `--root src/adapters`, the same file is under the excluded top-level `out/`. Other rules still apply at every depth, including the `build/` filter.

Before refreshing, check for build products such as `module/out/runtime.yaml`. GrepHopper stores eligible files in plaintext. Git ignore rules can keep untracked artifacts out of the index. They do not hide tracked files. A normal refresh picks up newly eligible paths. New Git snapshots use the same path rules, but `track sync` can reuse a previously published index for an unchanged SHA.

When a path matches a built-in filter, a failed `read` names the current rule. For tracked changes missing from the index, `review` can return `changes[].index_exclusion` with `source` and `rule`, for example `{"source":"builtin","rule":"directory:build"}`. This describes the current path policy. It does not establish whether the file exists or why a previous snapshot omitted it. Deletions and paths with no matching rule omit this field.

## Local source provenance

Working tree queries in CLI, MCP and HTTP return `provenance` from the same SQLite snapshot as the code. Each refresh samples Git before and after the inventory and checks file stamps again. If it detects a concurrent change, it retries once. A second mismatch aborts the refresh and preserves the previous snapshot. Branch switches or commits can update provenance even when `changed=0`. CLI `--snapshot` retains the stored values. Older databases report `source="unknown"` until refreshed.

Each pass checks up to four roots in parallel. SQLite writes stay on the calling thread. Changes made after a root's final check can appear on the next refresh.

For a Git worktree, `branch` and `head` identify the checked-out branch and full base commit. A detached checkout has a null branch. A branch without a first commit has a null head. A plain directory has `source="directory"` and null Git fields. A failed Git observation can return `source="unknown"` with a reason. A null `dirty` value means the state is unavailable.

- `dirty` describes the configured root, including staged changes, deletions and nonignored untracked paths, even outside the index extension list. Changes inside submodules require separate roots. External clean and process filters are disabled during inspection, so the result can differ from a Git client using those filters.
- `file_state` describes the whole file. For tracked paths GrepHopper compares the indexed bytes with the Git blob at the same path in `head`. The cached blob ID uses Git's object format. The existing `digest` remains the SHA-256 of the raw file. Checkout conversions such as CRLF can produce `modified` even when `dirty` is false. A change staged in Git can leave `dirty` true while the file on disk matches `head`.

Local `trace` and `impact` return `provenance_by_file[repo][path]` for each distinct file in the response. The value is the same object that `read` returns as `provenance` for that file in the same snapshot. The table covers `trace.nodes` and all of `impact.changed`, `affected`, `candidate_tests` and `candidates`, including ambiguous matches. An empty graph with no candidates returns an empty table. A missing or mismatched file record can produce `source="unknown"` and `head=null` even if the repository has a known commit.

Published projects use the existing `project`, `branch` and `sha` fields around the result. They never inherit the state of a local checkout.

## Local Git revisions

With [`revision`](usage.md#revision), GrepHopper resolves a local ref or full commit ID once per call. It reads raw Git blobs under one configured root, applies the usual file filters and builds a separate SQLite index. Paths are relative to that root, including when it is a subdirectory. This runs offline, skips working tree refresh and uses lexical search and the native graph without models, annotations or notes. The response includes the requested `revision` and resolved `sha`. Use the latter as `revision` for later reads and pages.

The first request can be expensive even for a single file. A server keeps at most one completed index keyed by root and SHA. It checks the requested revision again on every call. Building the index may require more than 256 MiB of temporary disk space. GrepHopper discards indexes larger than 256 MiB after the call. Separate CLI invocations rebuild the index.

The temporary database contains plaintext source, potentially including deleted code. Enable `--allow-revisions` only for trusted MCP and HTTP clients. GrepHopper uses a private directory outside the workspace and removes it on eviction, snapshot failure or normal shutdown. An abrupt termination can leave temporary files behind.

## Static graph

Python uses the standard library AST for declarations, calls and some type references. Other source languages use best-effort declaration patterns, brace ranges and call names. Markdown headings form sections. Files with no recognized declarations get a file-level fallback. This may miss file-level logic, overloads, macros, dynamic dispatch, indirection and framework callbacks. A parseable extension does not imply compiler-level coverage.

Static edges select a unique matching name in the nearest available scope. Scores are ranking heuristics. Same-file links score 0.83, repository-wide links 0.65 and workspace-wide guesses 0.32. Ambiguous matches in the preferred scope are omitted. Cross-repository same-name matches need manual confirmation. They do not establish an API contract or a runtime dependency.

## Retrieval coverage and edge provenance

The index adds searchable `chunk` rows for nonblank source gaps such as imports, module constants and text beyond the normal 600-line or 24,000-character symbol window. Each chunk spans at most 60 lines and normally at most 6,000 characters. Individual longer lines stay intact to preserve citations. Chunks are excluded from call resolution.

The SQLite view `edge_evidence` exposes the same edges with `origin` set to `native`. Confidence scores are ranking heuristics.

If a plain-looking source directory unexpectedly indexes zero files, check whether an ancestor is a Git worktree and ignores that directory. For example, Homebrew may ignore its installed Python library tree. Use a separate copy outside that worktree for benchmark fixtures.

## Cross-repository HTTP hypotheses

When a workspace contains at least two roots, GrepHopper looks for common Python client calls (`requests`, `httpx`, `client`, `session`, `http`), decorated Flask/FastAPI handlers, JS/TS `fetch` and Axios-style calls, and Express-style registrations on `app`, `router`, `server` or `fastify`. It compares the HTTP method and normalized path segments. Parameter names, query strings, fragments, host names and trailing slashes are ignored. A concrete client segment may match a server parameter. Ambiguous registrations, including overlaps with literal routes, are skipped. No requests are sent.

A match creates a directed `http_candidate` edge from the client site to the registration site with heuristic score 0.45. The `route_evidence` table records both repository roots, paths and one-based lines, plus method and normalized route. Several sites can support one edge. The `http_candidates` statistic counts evidence rows. A JavaScript registration can be a top-level chunk rather than the callback definition.

These are hypotheses. Matching does not prove service identity, deployment, reachability or payload compatibility. Dynamic construction, mounted router prefixes, indirect wrappers, method aliases and complex JS syntax may produce omissions or incorrect matches. Python uses AST and JavaScript uses a lightweight token scanner. Native refresh reparses route sites in changed files and rematches them against current registrations. Single-root workspaces skip route discovery.

## Refresh and native resolution in 0.3

Native Python resolution uses explicit import bindings within a repository and direct self/cls methods within the current class. An unresolved explicit import or arbitrary instance receiver stays available as a name for history review. It does not create a call edge to an unrelated same-name declaration. Search and graph confidence are heuristic. Dynamic imports, inheritance, path configuration and runtime method resolution still require corroborating evidence.

JavaScript and TypeScript indexing recognizes direct variable declarations with balanced arrow parameters, such as default object values. Complex JSX, regular expressions, and unsupported declaration forms can still limit coverage. Source line coordinates survive Unicode line separators inside literals.

An index upgrade may reparse existing sources once. GrepHopper retains workspace files and saved research.
