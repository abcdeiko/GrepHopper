# Search and context

GrepHopper searches identifiers, paths, symbol summaries, and indexed source. It splits camelCase and snake_case and ranks matches using field weights and inverse document frequency. English and Russian aliases cover common development and product terms. Graph relationships bring in relevant neighboring symbols. One file receives a smaller ranking advantage after it has appeared in the results.

In `auto` and `behavior` searches, English descriptions with at least three distinct search terms and no recognized identifier get an additional score for word coverage. For a five-result search GrepHopper checks up to 100 lexical candidates before expanding graph links. A short implementation matching several words can outrank a large class matching one rare word. Related terms together contribute at most one extra word to coverage. Phrases such as `logs in` can also match joined names such as `login`.

Russian descriptions work without an installed model. Query expansion recognizes inflections, phrases such as `по умолчанию` and technical terms. For example, `поток` can refer to a thread or a data stream. With several distinct concepts GrepHopper checks up to 300 lexical candidates for matches in declarations and called names before graph expansion. Repeating a synonym does not count as another concept.

Multiword questions normally favor implementation code over tests and documentation. Ask explicitly for tests, examples or documentation to include them at their usual weight. Use `source` to restrict the search to one source type. A recognized leading repository label such as `mobile-client` selects the preferred scope and stays out of the ranking query. Use `repo` for strict isolation.

For long Swift, Kotlin, Go and Rust symbols, explain mode favors excerpts that show a condition followed by distinct relevant method calls together. The normal excerpt size and token budget still apply. These search and excerpt changes work on existing indexes.

Run searches against a previously configured workspace.

```bash
grephopper search 'Где восстанавливаются покупки?'
grephopper search restorePurchases
grephopper get_context 'What calls restorePurchases and which tests cover it?' --mode impact --budget 1800
```

Search returns candidate symbols with ranking reasons. Context returns excerpts with repository, path, inclusive line range, and source digest. Excerpts of oversized single lines also give inclusive character columns. It estimates the size of its JSON payload at one token per three UTF-8 bytes. The exact token count depends on the client and tokenizer. Context modes for changes can promote likely test files. Treat graph links as hypotheses and check important relationships in source.

Search postings and embedding vectors live in the workspace SQLite database. Changes to source digests, symbol metadata, and optional source-backed descriptions update the affected postings and invalidate their vectors. A model-generated description helps locate source. Use the source excerpt to verify its claims. Verified memory participates only when all recorded source digests still match the index.

## Choose a repository and inspect a result

`search`, `get_context` and `grep` accept the same optional filters in MCP and the CLI.
Use absolute indexed roots from `overview`. Supply either `repo` or `repos`. The latter
is a list of up to 50 roots in MCP and a repeatable option on the command line.

```bash
grephopper get_context 'Как создаётся метка?' --repo /projects/android --language kotlin --source code
grephopper get_context 'Create a label' --intent compare --repos /projects/ios --repos /projects/android
grephopper grep sendLabel --whole-identifier --path-glob '**/src/main/**'
grephopper search LabelEditor --intent definition --diagnostics
grephopper search LabelEditor --intent usages --source tests
grephopper read --symbol-id "$SYMBOL_ID"
```

Set `SYMBOL_ID` to a search result's `id` before the last command.
MCP field names use underscores, for example `whole_identifier` and `symbol_id`.

- Explicit filters apply together before candidate limits and pagination. A graph expansion stays inside the same filters. Verified notes require every source to qualify. A repository name in a question gives a preference. If GrepHopper falls back to another repository, the reasons indicate this.
- `language` accepts a file extension or a language name such as `swift`, `kotlin` or `python`. `path_glob` and `exclude_glob` match the full relative path case-sensitively. A star can span directories. Leading `**/` also matches files at the root. `source` selects `code`, `tests` or `docs` using file names, directories and extensions.
- `grep` stays literal and case-sensitive. `whole_identifier` checks word boundaries. Follow `next_offset` on the same snapshot with unchanged filters. The default page contains up to 20 lines and the maximum is 50.
- `read` accepts either `path` or `symbol_id`. It returns inclusive lines, the file digest and `next_start` for continuing. A path defaults to 100 lines. A symbol defaults to its indexed span, capped at 300 lines per request. A missing path can produce suggestions within the selected root. Refresh the index before searching after a parser upgrade.

### Use the active file in a multi-root workspace

For working-copy `search`, `get_context` and `grep`, pass `--active-path /projects/ios/src/Store.swift` or MCP `active_path`. Use a canonical absolute file or directory path. GrepHopper selects the innermost indexed root containing it and rejects paths outside the workspace. Searches use indexed content, so unsaved editor changes stay out of the results.

An explicit `repo` or `repos` takes precedence over the tool's `active_path`. If none is supplied, GrepHopper uses `params._meta["grephopper/activePath"]` for the current MCP call, then falls back to `serve --active-path`. Use `--active-path '*'` or `"active_path": "*"` to search all roots for one call. An explicit `intent=compare` can span roots, as can an automatic comparison naming another repository. Use `repos` to choose the exact comparison set.

When an active file is set, use a direct comparison such as `Compare checkout in mobile vs server` or `Сравни checkout с repo server` to name another project. Both short forms `checkout mobile vs server` and `mobile vs server checkout` work. A question such as `How does connect compare server with client?` stays in the active project. Use `repo` to keep a comparison local if identifiers and project names overlap.

When set, the MCP server default appears in `overview.default_search_root`. On calls using an active path, the JSON-RPC response field `result._meta["grephopper/activeRoot"]` shows the selected root or `"*"` even for empty results. With `diagnostics=true`, parse the JSON in `result.content[0].text` and check `diagnostics.scope` for the search scope. For explicit multi-root comparisons, check the keys in `diagnostics.repositories`. A small `get_context` budget may leave no room for diagnostics.

This option controls retrieval only. Clients can still access other configured roots. Omit it for Git revisions and tracked projects. See the [CLI and MCP examples](usage.md#active-path).

## Search intent and diagnostics

`intent` defaults to `auto`. Use `definition` for exact declarations, `usages` for indexed callers and references, `tests` for test sources, `behavior` to look for an operation or `compare` to interleave independent searches per repository. Prefer an exact name when requesting usages. Bare names may match several implementations. A call site is evidence of a name in use, and its runtime target can remain ambiguous.

In `auto` mode, a single qualified name near the start of a question such as `How does Store.Put handle duplicates?` can promote its declaration. For Go, `Store.Put` can match a method on a value or pointer receiver. A package qualifier applies to free functions. When a receiver and a package share a name, both declarations can match. Use `path_glob` or `language` to narrow the results.

For questions about callers, use `usages` and the target name. Qualified Go lookups check the declaration at the end of each indexed call or reference. A filter such as `source=tests` selects caller files. An ambiguous call can be missing if the graph could not link it to a declaration. Search for the bare name to include unresolved references.

For questions such as `POST /v2/labels`, GrepHopper checks the HTTP method and route together. It recognizes common literal request calls, adjacent method and path properties, and simple path parameters. Dynamically assembled requests may be absent. Use literal `grep` for unrestricted text matches.

By default `search` returns a list. With `diagnostics=true` it returns `hits`, `diagnostics` and `limitations`. Inspect the lexical rank, final rank, score and number of earlier results from the same file. A missing lexical rank is possible for candidates from other sources. Counts refer to the bounded candidate pools. With diagnostics enabled, `get_context` includes retrieval information and identifies the symbol and rank for each cited range when space permits. Diagnostics share the context budget with the excerpts.

## Optional search and context settings

All options below are off by default. Existing calls keep their response format and the default context budget of 3000 estimated tokens. Try these commands from the project root using the [retrieval fixtures](../tests/fixtures/retrieval).

```sh
ROOT=tests/fixtures/retrieval
./bin/grephopper --root "$ROOT" index --prepare-search
./bin/grephopper --root "$ROOT" search enqueue_event --intent definition --limit 1 --fast
./bin/grephopper --root "$ROOT" get_context 'Where does the event queue check delay >= 0?' \
  --mode explain --behavioral --adaptive --compact --assess
```

- `index --prepare-search` builds or updates lexical tables during indexing. With SQLite's standard 2,000 KiB page cache, this step temporarily raises the cache target to 8 MiB. The result reports `search_documents` and `vector_cache` with covered and pending counts for each cached provider. An empty array means no cached vectors. Use `warm` to prepare embeddings separately.
- `search --lexical` and `get_context --lexical` keep text, graph and verified notes. They bypass translation, embeddings and the cross-encoder for this call, including fallback from an ambiguous fast lookup. The next request inherits the server's model settings as usual.
- `search --fast` with `intent=definition` and `limit=1` can skip ranking and model calls for a single ASCII identifier with one declaration after filtering. Its score reflects the exact name alone. Ambiguous or qualified names, matching verified notes and diagnostics use full ranking.
- `--behavioral` lets `search` and `get_context` reconsider fifth place for descriptive queries in `auto` or `behavior`. A close match can move up when terms occur near a condition and its outcome, or in both a Go declaration comment and its implementation. The first four search results keep their order.
- `get_context --adaptive` allows 4500 estimated tokens for descriptions and comparisons. Recognized names, definition lookups and HTTP method/path pairs get 3000. An explicit `budget` always wins.

In `explain` mode, `behavioral` can keep a function whole or prioritize a leading caller and its callee together when both fit. If the excerpts already show an entire dispatcher and one of its two branches, a short function called in the other branch of the same file may appear outside the ranked list. With diagnostics enabled, this excerpt has `role="alternate"`, a score of zero and a null rank. Go declaration comments that contributed to ranking are included only if space remains after packing code.

### Recover compact citations

With `get_context --compact`, `files` stores each distinct combination of `repo`, `path`, `digest` and optional `provenance` in first-citation order. Each `evidence` entry keeps the excerpt, symbol and inclusive coordinates. Its `file` is a zero-based index. The budget applies to this representation, so another excerpt may fit. Both formats count the outer revision or tracked branch metadata towards the budget. A small budget can leave less room for code or fail if the version metadata alone does not fit.

Given the decoded tool payload in `response`, expand citations before passing them to a reader that expects the default format.

```python
context = response.get("result", response)  # Unwrap a revision or a tracked branch.
citations = []
for item in context.get("evidence", []):
    citation = item.copy()
    file_index = citation.pop("file")
    citation.update(context["files"][file_index])
    citations.append(citation)
```

### Check a condition in the excerpts

`get_context --assess` checks only visible excerpts for simple comparisons, literals and selected actions. For example, a guard `delay < 0` may flag a question about `delay >= 0`. A named threshold such as `count < MAX_ROWS` must match both identifiers, including case. When multiple recognized guards contain the inverse comparison, the check withholds the pointer.

For a recognized return question such as `Does status return 'empty' when n >= 1?`, the inverse guard must lead directly to the same quoted string in the excerpt. A different early return can support the claim. Ambiguous values, expressions and repeated literals can suppress the warning. The check can miss multiline conditions and cannot establish general control flow. **Every `assessment.status` leaves the claim unverified.** Inspect the cited control flow before answering.

| Status | What to check |
|---|---|
| `possible_counterevidence` | Read `evidence[evidence_index]` at `line` and optional `guard_line`. The index starts at zero and file lines start at one. |
| `missing_condition` | Look for the terms in `missing` outside the selected excerpts or under another spelling. |
| `no_candidates` | Broaden the query or filters. |
| `no_excerpt` | Candidates were found. Try a larger budget to fit an excerpt. |
| `unverified` | The check was inconclusive. Optional `unseen_literals` lists up to two values absent from the excerpts. A function can handle example inputs without spelling them out. |

A small budget can shorten the response, reduce the assessment to `unverified` or omit optional fields entirely.

## Optional embeddings

The local E5 provider reuses up to 256 recent query batches in memory for the lifetime of the loaded model. A batch key uses a digest for each input in order, including any translation. The cache stores vectors and keys, does not retain the E5 input strings, and is separate from document vectors in SQLite. Translation has its own in-memory text cache.

Set `GREPHOPPER_EMBED_MODEL` to an embedding model you already pulled in Ollama, then run a GrepHopper search. Search works without Ollama when this variable is empty or unset.

```bash
export GREPHOPPER_EMBED_MODEL=nomic-embed-text
grephopper search 'Where does the system recover a session after a cold launch?'
```

The default Ollama origin is `http://127.0.0.1:11434`. Use `GREPHOPPER_OLLAMA_URL` to select a different HTTP origin on `127.0.0.1` or `[::1]`. GrepHopper sends the query and bounded code excerpts to the selected loopback process. Requests disable HTTP proxies and redirects. A failed model request fails the command. Clear `GREPHOPPER_EMBED_MODEL` to continue with lexical and graph search.

Each search embeds up to 64 uncached symbols, prioritizing lexical candidates and then filling coverage from the workspace. Cosine ranking uses all cached vectors for the selected model. A cold vector cache may miss relevant symbols outside the first batch. Use `grephopper warm --limit 1000` to prepare vectors before searching. Repeat until the reported pending count reaches zero. Use a new model tag or a fresh workspace database when changing a model's weights under the same name.

Callers using the Python API can supply their own `EmbeddingProvider`. Its `identity` must distinguish different models and model versions. GrepHopper includes a loopback Ollama client and leaves other providers to the caller.

## In-process multilingual search

On a fresh checkout, run `./bin/setup-vectors` once. It installs the optional dependencies in a private environment and verifies the pinned [quantized multilingual E5 model](https://huggingface.co/Xenova/multilingual-e5-small) and tokenizer by SHA-256. Use `./bin/grephopper-semantic` instead of the basic launcher for CLI and MCP. The model runs on CPU with a 192-token input limit, masked mean pooling and separate query and passage prefixes. No server is required. The model directory can also be selected via `GREPHOPPER_E5_DIR`, which takes precedence over Ollama.

Use `./bin/grephopper-semantic --root /path/project warm --limit 1000` to build the cache. Repeat while pending remains positive. For smaller scopes, GrepHopper selects matching document IDs before scoring their vectors. Scores are exact within the available vectors for the selected provider and filters. The hybrid rank combines normalized lexical scores with rank-decayed lexical and cosine matches, exact identifiers, verified notes and one-hop graph neighbors. Tied scores receive the same rank within a candidate list. Scores indicate ordering within one query. They are not calibrated probabilities.

### Search while the cache fills

Start a finite background job in your shell and issue a query in the same workspace. Use an existing project path for `ROOT`.

```sh
ROOT=/path/project
./bin/grephopper-semantic --root "$ROOT" index --prepare-search
./bin/grephopper-semantic --root "$ROOT" warm --all --progress &
warm_pid=$!
./bin/grephopper-semantic --root "$ROOT" search 'restore a session' --lexical
wait "$warm_pid"
```

`--all` covers the number of missing vectors observed in the first batch. Use `--limit N` instead to bound the number of new vectors. With either `--all` or `--progress`, the command releases the workspace lock after each batch of up to 32 vectors. Other clients can wait for the initial refresh or a batch. `--progress` writes counts to stderr and keeps a single final JSON object on stdout. If another client updates the index during this job, inspect `pending` at the end and run another pass if needed.


## Retrieval changes in 0.2

- Use `search 'InvoiceController.submit()'` or `search 'InvoiceController::submit'` to distinguish methods with the same name. When the indexed declaration ranges indicate nesting, results include `qualified_name`. This is a source-range heuristic. It cannot resolve all inherited, extended or dynamically dispatched methods.
- Named declarations receive more lexical weight than unstructured source chunks. Literal lookup with `grep` remains useful for constants, punctuation and exact text. Embeddings include inferred enclosing names.
- A verified note returned in `get_context` includes a `lookup` object with the `memory_detail` tool name and arguments. Use it to inspect original sources and historical citations.
- SQLite records files affected by source, symbol or generated annotation changes. The next search recomputes terms and inferred scopes for these files. For symbols that remain in place, it writes only new or changed weights and removes obsolete terms. Deletions and moves remove the previous postings. The affected files lose cached vectors even when a term survives, since changing a parent can affect every nested symbol. Other files retain cached vectors. An indexer that rewrites many unchanged symbols can invalidate additional files.
- The first search or warm-up after upgrading from 0.1 rebuilds the derived search tables and clears old vectors because the indexed fields changed. Run `warm` until pending reaches zero for full vector coverage. Existing notes and source indexes are retained. Use separate databases if running 0.1 and 0.2 side by side.

## Local Russian query expansion

The optional Marian model adds an English version of a Russian question to the search terms and combines the two E5 query vectors. GrepHopper retains the original query and exact identifier checks. Setup downloads pinned model files and verifies checksums. Queries and translations stay in the local process after setup.

```sh
./bin/setup-translation
GREPHOPPER_TRANSLATE_DIR="$PWD/.grephopper/translate" \
  ./bin/grephopper-semantic get_context 'Где вычисляется объём заказа?'
```

For MCP, put `GREPHOPPER_TRANSLATE_DIR` in the environment of the server command using an absolute path. A context result may include `query_translation`. Examine it when the question relies on an unfamiliar identifier, domain term or negation. Translation applies to short questions with at least three Russian words. Its greedy decoder limits source and output length. An identical question in a long-lived process can reuse the local translation. Retained query terms supplement the translation when it changes identifiers or wording. [Model and license](https://huggingface.co/Helsinki-NLP/opus-mt-ru-en) · [ONNX conversion](https://huggingface.co/Xenova/opus-mt-ru-en)

For ordinary searches and `get_context` in `explain` mode, local E5 can use additional clues when Marian returns a translation. It first checks up to 40 lexical matches in the requested scope. To reinforce a translated clue, functions or methods from at least two files in a single repository must account for at least half the production code matches. When the sample includes tests or documentation, no single file may account for half or more of those functions and methods in that repository. This limits the influence of repeated terms in one file and its tests. Descriptions made up of literal English terms keep their usual ranking even when the question opens in Russian.

With several distinct concepts, the lexical stage checks whether the translation and the Russian vocabulary agree with the function name, its owner or the opening of its summary. The encoder can receive up to five missing vocabulary words supported by the first five lexical hits within the requested scope. These hints only affect the English vector input. The original translation remains available in `query_translation`. When the question already supplies literal English terms alongside several concepts, those terms retain priority over inferred synonyms.

Translated descriptions use a common window of 40 candidates per list for short result sets, so asking for more hits does not change the starting points for graph expansion. The window grows when more than 40 hits are requested. Tests receive less weight for translated behavior questions unless requested. When there is enough production code evidence, a narrow spread among the first 40 cosine scores reduces the weight of the semantic ranking. The search also favors matching methods over enclosing types unless the question names the type of declaration. These adjustments use the existing document vectors. They are skipped for exact targets, explicit source categories, comparisons, other context modes, other embedding providers and requests using the cross-encoder. No index rebuild or additional model is required.

Set `GREPHOPPER_TRANSLATE_THREADS` to an integer from 1 to 64 to tune Marian's ONNX CPU threads per operation. The default is 4. Set it in the server environment before starting MCP.

## Experimental cross-encoder

The optional CPU cross-encoder scores the first 24 candidates and preserves exact identifier precedence. On a local set of 24 Go and JavaScript questions, adding the cross-encoder to E5 reduced top-five hits from 13 to 11 and added substantial latency. Both runs used E5 without translation. Measure both profiles on your own questions before enabling it.

```sh
./bin/setup-reranker
GREPHOPPER_RERANK_DIR="$PWD/.grephopper/reranker" \
  ./bin/grephopper-semantic search 'Where does the reader keep its offset?'
```

The pinned quantized model uses ONNX Runtime. [Model and license](https://huggingface.co/cross-encoder/mmarco-mMiniLMv2-L12-H384-v1)

## Retrieval regression checks

The [CI workflow](../.github/workflows/retrieval.yml) runs the native profile with Python 3.11. From the project root, leave both model variables unset for the same check. The model test is skipped if either path is missing. An invalid configured directory fails the test.

```sh
PYTHONHASHSEED=0 python3 -B -m unittest -v tests.test_retrieval_eval
```

To run both profiles, use Python with the `vectors` and `translation` extras installed. Set both paths to local model directories. [The test module](../tests/test_retrieval_eval.py) gives the exact command for the environment and weights created by `./bin/setup-translation`.

```sh
GREPHOPPER_E5_DIR=/path/to/e5 GREPHOPPER_TRANSLATE_DIR=/path/to/translate \
  python3 -B -m unittest -v tests.test_retrieval_eval
```

The fixed Russian and English questions cover one small Python file and one small TypeScript file. Hit@5 and MRR@5 track the primary function. Recall@5 and full@3000 also require a related function where specified. The suite checks citation text, ranges and digests, and expects a warning with the relevant source for misleading premises. Use a separate representative corpus to measure latency, retrieval quality on other projects or the effect of `behavioral`.

## Evidence in 0.3

Exact declarations keep priority when the context budget is small. A warning describes gaps in the terms and aliases visible in the selected excerpts. Terms can miss valid paraphrases or match an unrelated behavior. Read the actual cited code before drawing a conclusion. Research uses the same caveats and marks clipped source with inclusive columns. Source lines count CR and LF boundaries while preserving Unicode characters within a line.
