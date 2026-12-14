# Search and context

GrepHopper searches identifiers, paths, symbol summaries, and indexed source. It splits camelCase and snake_case and ranks matches using field weights and inverse document frequency. English and Russian aliases cover common development and product terms. Graph relationships bring in relevant neighboring symbols. One file receives a smaller ranking advantage after it has appeared in the results.

Run searches against a previously configured workspace.

```bash
grephopper search 'Где восстанавливаются покупки?'
grephopper search restorePurchases
grephopper get_context 'What calls restorePurchases and which tests cover it?' --mode impact --budget 1800
```

Search returns candidate symbols with ranking reasons. Context returns excerpts with repository, path, inclusive line range, and source digest. Excerpts of oversized single lines also give inclusive character columns. It estimates the size of its JSON payload at one token per three UTF-8 bytes. The exact token count depends on the client and tokenizer. Context modes for changes can promote likely test files. Treat graph links as hypotheses and check important relationships in source.

Search postings and embedding vectors live in the workspace SQLite database. Changes to source digests, symbol metadata, and optional source-backed descriptions update the affected postings and invalidate their vectors. A model-generated description helps locate source. Use the source excerpt to verify its claims. Verified memory participates only when all recorded source digests still match the index.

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
