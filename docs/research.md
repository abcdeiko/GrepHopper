# Research and change analysis

`research(db, query, budget=4000, synthesize=False, *, research_model=None)` locates relevant symbols, traverses two graph levels, reads bounded source fragments, verifies disk hashes and returns a report with `E1` citations. The default report describes retrieved evidence and recorded relationships without calling a generator. A SHA-256 mismatch is reported as stale evidence. Static graph confidence comes from the indexer. Confirm runtime behavior independently.

`trace` follows both directions of the graph. `impact` resolves an exact symbol ID first, then an exact symbol name, and follows incoming edges to identify possible consumers and test candidates. Ambiguous names return candidates requiring an exact ID. Natural-language queries use the first search result as a tentative target and expose alternative candidates. Traversal has a hard bound of 160 nodes and six levels. These candidates do not replace executing tests or dynamic analysis.

`review(db, base='HEAD')` compares a validated commit to tracked worktree and staged changes in all indexed repositories. It maps changed line ranges to symbols, traverses consumers, and proposes review questions and test candidates. Indexed untracked paths receive addition hunks and full impact analysis. Renames appear as deletion and addition, and empty or unindexed repositories require explicit indexing first. The operation reads the working tree and does not modify Git state. It scopes all Git paths relative to each configured root, treats paths literally, strips inherited Git environment overrides and disables external diff/textconv programs. It does not post comments externally.

## Selecting the research model

For one CLI request, use `research` or `save_research` with `--synthesize --research-model PROFILE`. For Python, pass the result of `grephopper.research_model.resolve(profile)` as the keyword-only `research_model` argument with `synthesize=True`. The selection overrides the generator environment for that request. An unavailable model fails the request. GrepHopper never switches profiles automatically.

- `astra-low` selects `gpt-6.3-astra` with low reasoning effort.
- `terra-low` selects `gpt-6.1-terra` with low reasoning effort.
- `qwen-local` selects the local MLX directory from `GREPHOPPER_MLX_DIR`. The [CLI examples](usage.md#выбор-модели-для-исследования) show how to select the installed 27B weights and keep E5 local for all three profiles.

For MCP, the server owner selects a profile with `serve --allow-synthesis --research-model PROFILE`. The client requests `synthesize: true` on each tool call. `save_research` also requires `--allow-memory`. Tool arguments cannot change the profile. Restart without `--research-model` to restore environment-based selection. The local HTTP read API does not expose synthesis.

### Codex transport

Use a cloud profile only if you can share the question and excerpts from **every indexed root**, including follow-up hits. Each round sends the instruction, question and fresh excerpts with evidence IDs, relative paths and line ranges on stdin. The adapter rejects unsafe paths and some common secret patterns. This check can miss private data.

Each round runs a fresh `codex exec` process with an empty working directory and isolated home. The adapter requests ChatGPT login and links the existing `auth.json` from `$CODEX_HOME` (default `~/.codex`) into the temporary Codex home. It does not copy credentials or pass API keys. The command disables user configuration, project instructions, memory, web search, shell, MCP and other tools. Unexpected tool events, malformed output, a failed turn or a nonzero exit invalidate the response. A transient transport error can precede a valid final message and completed turn. GrepHopper does not retry the call.

## Evidence and limits

The `budget` parameter limits source payload using conservative UTF-8 byte accounting, including per-fragment citation overhead. The complete response also contains metadata and report text and can exceed this budget. `source_budget` is clamped between 64 and 100000.

Synthesis allows up to three rounds and up to two follow-up searches of 400 characters each per round. Each query is searched once, results are expanded through one graph level, and the same total source budget applies across accumulated evidence. Half of the budget is reserved for follow-up hits. Existing snippets and their identifiers remain stable. Research stops when there are no new queries, no additional evidence, or the call limit is reached. GrepHopper checks citation IDs against fresh evidence. Verify that each cited excerpt supports the claim.

The result includes `iterations` and `model_usage`. The latter reports `calls` and `input_bytes` across rounds. The 120000-byte aggregate limit applies to GrepHopper's serialized request envelopes. The actual stdin payload for Codex contains only the two joined research messages. Explicit selections also report `profile`, `provider`, `model` and `effort`.

| Transport | Per-round limits for research |
|---|---|
| Codex CLI | 90 seconds and 2000000 bytes of JSONL output. No requested token cap. |
| MLX | Up to 128 generated tokens. |
| HTTP | 30-second timeout and 1200 requested output tokens. |

For Codex, `model_usage.codex_usage` contains native counters for each round. An empty object means no counts were available. If any round omits the output count, aggregate `output_tokens` is `null`. Cached input and reasoning tokens are already part of the corresponding totals. GrepHopper does not estimate price or subscription usage.

## Environment-based generation and review

Without an explicit profile, synthesis uses MLX when `GREPHOPPER_MLX_DIR` is set. Otherwise set `GREPHOPPER_LLM_URL` to the complete OpenAI-compatible chat completions URL and configure `GREPHOPPER_LLM_MODEL`. `GREPHOPPER_LLM_KEY` is optional. HTTP receives the serialized task and evidence, including repository metadata. HTTPS and loopback HTTP are supported. Redirects are rejected. The endpoint must return JSON. `review`, `model_json` and `enrich` always use this environment-based selection.

`review(db, base='HEAD', synthesize=True)` can produce model findings from changed current indexed source and related graph consumers. Each finding must cite evidence covering a changed new line and use the exact changed path. Raw diff text and historical source are never sent. Stale source, deleted files, and changes with no indexed current source receive explicit skip reasons. Changed-line windows receive priority over graph consumers. The coverage_incomplete field identifies omitted changed lines when the source budget is insufficient. At most three changed files are analyzed by the model per call. Findings describe potential bugs and still require independent verification. Indexed roots retained in workspace settings allow review after deleting all indexed files. Untracked paths are returned only if they exist in the source index.

`model_json(system, data)` provides a single explicitly requested JSON response using the same model configuration, timeout, transport checks, request byte limit and output token limit. It supports semantic enrichment without a second transport implementation. Callers must validate the response schema and grounding for their own use case.

The optional Apple Silicon launcher uses in-process MLX generation instead of HTTP. The local research prompt requests a concise answer and source IDs, then validates IDs against the supplied evidence. Local review maps the model's reported file and line back to supplied excerpts and flags derived references. The HTTP-specific timeout and wire format do not apply to MLX. Both paths can reject malformed output. Keep original source available for verification.

On Apple Silicon, `./bin/setup-local --quality` installs the pinned 4-bit Qwen3.5‑9B model and verifies every downloaded file against its SHA-256 digest. The weights occupy about 6 GB. After installation, `./bin/grephopper-local` selects that profile for local synthesis by default. Set `GREPHOPPER_MLX_DIR` to an absolute path to select another installed model. Local synthesis requests the tokenizer's direct-answer mode.

MLX and Codex share the same research format. A model can request additional evidence by writing `НЕДОСТАТОЧНО ДАННЫХ` or `NOT ENOUGH EVIDENCE` and placing `SEARCH query` on a separate line. The parser accepts an empty citation field before the abstention marker. It discards a same-line explanation when the next nonempty line is a valid search directive. Only the search query enters retrieval. Neither the explanation nor the abstention's citation prefix becomes a claim. A factual answer still needs valid evidence IDs.

## Experimental ranking for Russian questions

Set `GREPHOPPER_BEHAVIOR=1` for the process running synthesized research. For example, from the checkout with the local models installed, run

```sh
GREPHOPPER_BEHAVIOR=1 GREPHOPPER_E5_DIR="$PWD/.grephopper/e5" \
  GREPHOPPER_MLX_DIR="$PWD/.grephopper/qwen36-27b" \
  .grephopper/mlx/bin/python -B bin/grephopper --root /path/project \
  research --synthesize --budget 4000 'Что возвращается при истечении времени ожидания?'
```

For MCP, set the same environment variables before starting the server. Unset `GREPHOPPER_BEHAVIOR` or set it to `0` and restart the process to restore the default order. No reindexing is required. Saved synthesized reports use a separate cache key when the option is on.

For questions containing Russian letters, the option adjusts the order of the existing candidates before excerpts are packed. It favors executable code matching several terms and lowers the priority of tests, type declarations, and broad containers. Exact identifier matches and recognized named implementations retain their normal ordering. Questions about a test or a type definition can lose relevant evidence. Public search, ordinary context lookup, and research without synthesis keep their existing behavior. The option adds no model calls of its own.

## Experimental caller and result packing

Set `GREPHOPPER_JOINT_PACK=1` for synthesized research to try the following configuration independently of the ranking experiment.

```sh
GREPHOPPER_JOINT_PACK=1 GREPHOPPER_E5_DIR="$PWD/.grephopper/e5" \
  GREPHOPPER_MLX_DIR="$PWD/.grephopper/qwen36-27b" \
  .grephopper/mlx/bin/python -B bin/grephopper --root /path/project \
  research --synthesize --budget 4000 'Что возвращается при истечении времени ожидания?'
```

The packer looks for a call from the first result to another of the top ten candidates in the same repository. It tries to keep the call and a contiguous excerpt of the target together, transferring unused space to the longer side. In long definitions it also prefers windows containing a condition and an outcome. Both excerpts must fit the current budget. The option leaves search order and model settings unchanged.

Static edges can point to the wrong implementation. Outside Python the call check uses syntax heuristics. A nearby return may belong to a different branch, and making room for the second excerpt can displace useful evidence.

For MCP set the variable before starting the server. Unset it or set it to `0` and restart the process to restore the default. The flag separates saved synthesized reports in the cache. Existing indexes can be reused.

## Experimental ranking of linked excerpts

Set `GREPHOPPER_PAIR_RANK=1` before starting the CLI or MCP server. This enables joint packing with a question-dependent choice of caller and callee. It takes precedence over `GREPHOPPER_JOINT_PACK`. Set both variables to `0` or unset them and restart the server to restore the default.

```sh
GREPHOPPER_PAIR_RANK=1 GREPHOPPER_E5_DIR="$PWD/.grephopper/e5" \
  GREPHOPPER_MLX_DIR="$PWD/.grephopper/qwen36-27b" \
  .grephopper/mlx/bin/python -B bin/grephopper --root /path/project \
  --snapshot research --research-model qwen-local --synthesize --budget 4000 \
  'Что возвращает обработчик при пустом вводе и коде 42?'
```

Only synthesized research uses this option. Within the first 32 research hits it considers up to 32 direct call edges in the same repository. It checks the call in the source and scores each pair on the excerpts that actually fit. The score combines the two ranks with a capped bonus for distinct clues such as a number, a quoted value or a condition about empty input. Each clue counts once across the pair. A pair that displaces the first hit needs stronger support. Explicitly named first hits are protected. Ambiguous targets, overlapping definitions and pairs that exceed either budget are skipped.

The public ranking, index, model configuration and source limits stay unchanged. Synthesized reports use a separate cache key. The option makes no extra model calls for scoring. Different excerpts can change whether the model requests a follow-up. Static calls and textual conditions are approximate, especially with dynamic dispatch, overloaded names and negation. A selected branch can still displace useful evidence.

## Removed declarations in 0.2

For tracked modifications, type changes and deletions, inspect `changes[].base_comparison`. GrepHopper parses eligible regular files at the resolved base commit locally. A drop in the number of declarations sharing a name and kind produces an entry with historical line ranges. Current unresolved name references are still available after an edge disappears. The report lists potential consumers, surviving same-name declarations, and a bounded impact analysis including possible tests.

Treat a missing declaration as a review lead. Moves, renamed symbols, overloads, shadowed names and dynamic calls need manual confirmation. The result describes the containing caller symbol, not an exact invocation line. Check coverage and truncation fields. Historical source text is excluded from the model request. Deletions still need human review of the diff.
