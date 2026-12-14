"""Local multilingual E5 inference. No network or model downloads at query time."""

import hashlib
from functools import lru_cache
from pathlib import Path


class LocalE5:
    def __init__(self, directory):
        try:
            import onnxruntime as ort
            import tokenizers
        except ImportError as exc:
            raise ValueError(
                "Install grephopper-local[vectors] for local E5 inference"
            ) from exc
        root = Path(directory).expanduser()
        model = root / "model_quantized.onnx"
        tokenizer = root / "tokenizer.json"
        digest = hashlib.sha256()
        for path in (model, tokenizer):
            with path.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
        self.identity = "e5-mean-192-v1:" + digest.hexdigest()
        self.tokenizer = tokenizers.Tokenizer.from_file(str(tokenizer))
        self.tokenizer.enable_truncation(max_length=192)
        self.tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        self.session = ort.InferenceSession(
            str(model), options, providers=["CPUExecutionProvider"]
        )

    def _encode(self, texts, prefix):
        import numpy as np

        if not texts:
            return []
        encoded = self.tokenizer.encode_batch([prefix + s for s in texts])
        ids = np.asarray([e.ids for e in encoded], dtype=np.int64)
        mask = np.asarray([e.attention_mask for e in encoded], dtype=np.int64)
        hidden = self.session.run(
            ["last_hidden_state"],
            {
                "input_ids": ids,
                "attention_mask": mask,
                "token_type_ids": np.zeros_like(ids),
            },
        )[0]
        weights = mask[:, :, None].astype(np.float32)
        return ((hidden * weights).sum(axis=1) / weights.sum(axis=1)).tolist()

    def embed(self, texts):
        return self._encode(texts, "passage: ")

    def embed_query(self, texts):
        return self._encode(texts, "query: ")


@lru_cache(maxsize=1)
def local_e5(directory):
    return LocalE5(directory)


class LocalReranker:
    """Score a bounded set of (question, passage) pairs inside the process."""

    def __init__(self, directory):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        root = Path(directory).expanduser().resolve(strict=True)
        self.tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=256, strategy="longest_first")
        self.tokenizer.enable_padding(
            pad_id=self.tokenizer.token_to_id("<pad>"), pad_token="<pad>"
        )
        options = ort.SessionOptions()
        options.intra_op_num_threads = 4
        self.session = ort.InferenceSession(
            str(root / "model.onnx"), options, providers=["CPUExecutionProvider"]
        )

    def scores(self, query, passages):
        import numpy as np

        logits = []
        for i in range(0, len(passages), 8):
            encoded = self.tokenizer.encode_batch(
                [(query[:2000], passage) for passage in passages[i : i + 8]]
            )
            feed = {
                "input_ids": np.asarray([e.ids for e in encoded], dtype=np.int64),
                "attention_mask": np.asarray(
                    [e.attention_mask for e in encoded], dtype=np.int64
                ),
            }
            output = self.session.run(["logits"], feed)[0].reshape(-1)
            if len(output) != len(encoded) or not np.isfinite(output).all():
                raise ValueError("Invalid local reranker output")
            logits.extend(output.tolist())
        return logits


@lru_cache(maxsize=1)
def local_reranker(directory):
    return LocalReranker(directory)
