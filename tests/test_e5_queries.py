"""Exercise local E5 query reuse without optional inference dependencies."""

import gc
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
from weakref import ref

from grephopper import vectors


class E5Queries(unittest.TestCase):
    def setUp(self):
        vectors.local_e5.cache_clear()
        self.addCleanup(vectors.local_e5.cache_clear)
        runtime = SimpleNamespace(
            SessionOptions=SimpleNamespace, InferenceSession=lambda *a, **kw: Mock()
        )
        self.enterContext(
            patch.dict(sys.modules, onnxruntime=runtime, tokenizers=Mock())
        )

    def model(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "model_quantized.onnx").write_bytes(b"model")
        (root / "tokenizer.json").write_bytes(b"tokenizer")
        model = vectors.local_e5(root)
        model._encode = Mock(
            side_effect=lambda texts, prefix: [[float(len(t))] for t in texts]
        )
        return model

    def test_scopes_reuse_queries_and_return_independent_lists(self):
        model = self.model()
        batch = ["где", "where"]
        for _ in range(20):
            rows = model.embed_query(batch)
            self.assertEqual(rows, [[3.0], [5.0]])
            rows[0][0] = 0.0
            rows.pop()
        model._encode.assert_called_once_with(tuple(batch), "query: ")
        for _ in range(2):
            model.embed(batch)
            model._encode.assert_called_with(batch, "passage: ")
        self.assertEqual(model._encode.call_count, 3)

    def test_batch_boundaries_order_and_translation_affect_padding(self):
        model = self.model()
        batches = [
            ["a"],
            ["a", "bc"],
            ["bc", "a"],
            ["a", "b"],
            ["ab", "c"],
            ["a\0b", "c"],
            ["a", "b\0c"],
        ]
        for batch in batches * 2:
            self.assertEqual(model.embed_query(batch), [[float(len(t))] for t in batch])
        self.assertEqual(model._encode.call_count, len(batches))

    def test_only_small_batches_enter_the_256_entry_lru(self):
        model = self.model()
        for i in range(256):
            model.embed_query([str(i)])
        for batch in (["x" * 8193], ["a", "b", "c"]):
            model.embed_query(batch)
            model.embed_query(batch)
        model.embed_query(["0"])
        self.assertEqual(model._encode.call_count, 260)
        model.embed_query(["256"])
        model.embed_query(["0"])
        model.embed_query(["1"])
        self.assertEqual(model._encode.call_count, 262)

    def test_failed_query_is_retried(self):
        model = self.model()
        model._encode.side_effect = [ValueError("inference failed"), [[1.0]]]
        with self.assertRaisesRegex(ValueError, "inference failed"):
            model.embed_query(["q"])
        for _ in range(2):
            self.assertEqual(model.embed_query(["q"]), [[1.0]])

    def test_cache_retains_neither_query_text_nor_evicted_sessions(self):
        class Question(str):
            pass

        first = self.model()
        text = Question("private question")
        question, session = ref(text), ref(first.session)
        first._encode = lambda *_: [[1.0]]
        first.embed_query([text])
        del text
        self.assertIsNone(question())
        other = self.model()
        self.assertEqual(first.identity, other.identity)
        self.assertEqual(other.embed_query(["private question"]), [[16.0]])
        del first
        gc.collect()
        self.assertIsNone(session())

    def test_unrelated_queries_run_concurrently(self):
        model = self.model()
        ready = Barrier(2, timeout=5)

        def encode(texts, prefix):
            ready.wait()
            return [[float(texts[0])]]

        model._encode = encode
        with ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(pool.map(model.embed_query, (["1"], ["2"])))
        self.assertEqual(rows, [[[1.0]], [[2.0]]])

    def test_concurrent_startup_shares_a_single_session(self):
        start = Barrier(4, timeout=5)
        duplicate = Event()
        loads = []

        def load(directory):
            loads.append(directory)
            if len(loads) > 1:
                duplicate.set()
            duplicate.wait(timeout=0.1)
            return object()

        def run(_):
            start.wait()
            return vectors.local_e5("model")

        with (
            patch.object(vectors, "LocalE5", load),
            ThreadPoolExecutor(max_workers=4) as pool,
        ):
            self.assertEqual(len(set(pool.map(run, range(4)))), 1)
        self.assertEqual(loads, ["model"])
        self.assertEqual(vectors.local_e5.cache_info().hits, 3)
