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

## Search intent and diagnostics

`intent` defaults to `auto`. Use `definition` for exact declarations, `usages` for indexed callers and references, `tests` for test sources, `behavior` to look for an operation or `compare` to interleave independent searches per repository. Prefer an exact name when requesting usages. Bare names may match several implementations. A call site is evidence of a name in use, and its runtime target can remain ambiguous.

In `auto` mode, a single qualified name near the start of a question such as `How does Store.Put handle duplicates?` can promote its declaration. For Go, `Store.Put` can match a method on a value or pointer receiver. A package qualifier applies to free functions. When a receiver and a package share a name, both declarations can match. Use `path_glob` or `language` to narrow the results.

For questions about callers, use `usages` and the target name. Qualified Go lookups check the declaration at the end of each indexed call or reference. A filter such as `source=tests` selects caller files. An ambiguous call can be missing if the graph could not link it to a declaration. Search for the bare name to include unresolved references.

For questions such as `POST /v2/labels`, GrepHopper checks the HTTP method and route together. It recognizes common literal request calls, adjacent method and path properties, and simple path parameters. Dynamically assembled requests may be absent. Use literal `grep` for unrestricted text matches.

By default `search` returns a list. With `diagnostics=true` it returns `hits`, `diagnostics` and `limitations`. Inspect the lexical rank, final rank, score and number of earlier results from the same file. A missing lexical rank is possible for candidates from other sources. Counts refer to the bounded candidate pools. With diagnostics enabled, `get_context` includes retrieval information and identifies the symbol and rank for each cited range when space permits. Diagnostics share the context budget with the excerpts.

## Optional embeddings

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

Use `./bin/grephopper-semantic --root /path/project warm --limit 1000` to build the cache. Repeat while pending remains positive. Warm-up time can be substantial on large repositories. Vectors are searched by an exact linear scan in batches. The hybrid rank combines normalized lexical scores with rank-decayed lexical and cosine matches, exact identifiers, verified notes and one-hop graph neighbors. Tied scores receive the same rank within a candidate list. Scores indicate ordering within one query. They are not calibrated probabilities.


## Retrieval changes in 0.2

- Use `search 'InvoiceController.submit()'` or `search 'InvoiceController::submit'` to distinguish methods with the same name. When the indexed declaration ranges indicate nesting, results include `qualified_name`. This is a source-range heuristic. It cannot resolve all inherited, extended or dynamically dispatched methods.
- Named declarations receive more lexical weight than unstructured source chunks. Literal lookup with `grep` remains useful for constants, punctuation and exact text. Embeddings include inferred enclosing names.
- A verified note returned in `get_context` includes a `lookup` object with the `memory_detail` tool name and arguments. Use it to inspect original sources and historical citations.
- SQLite records files affected by source, symbol or generated annotation changes. The next search rebuilds postings, inferred scopes and vector entries for those files. Moving or renaming a parent can change every nested symbol. Other files retain cached vectors. An indexer that rewrites many unchanged symbols can invalidate additional files.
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

## Experimental cross-encoder

The optional CPU cross-encoder scores the first 24 candidates and preserves exact identifier precedence. This run mode is useful for comparisons. On the Go and JavaScript set it tied E5 on top-five hits, ranked correct results lower overall and added substantial latency.

```sh
./bin/setup-reranker
GREPHOPPER_RERANK_DIR="$PWD/.grephopper/reranker" \
  ./bin/grephopper-semantic search 'Where does the reader keep its offset?'
```

The pinned quantized model uses ONNX Runtime. [Model and license](https://huggingface.co/cross-encoder/mmarco-mMiniLMv2-L12-H384-v1)

## Evidence in 0.3

Exact declarations keep priority when the context budget is small. A warning describes gaps in the terms and aliases visible in the selected excerpts. Terms can miss valid paraphrases or match an unrelated behavior. Read the actual cited code before drawing a conclusion. Research uses the same caveats and marks clipped source with inclusive columns. Source lines count CR and LF boundaries while preserving Unicode characters within a line.
