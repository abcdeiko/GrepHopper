"""Optional local Russian-to-English query expansion with Marian ONNX."""

import json
import re
from functools import lru_cache
from pathlib import Path

_RUSSIAN = re.compile(r"[а-яё]{2,}", re.IGNORECASE)


class RussianTranslator:
    def __init__(self, directory):
        import onnxruntime as ort
        from sentencepiece import SentencePieceProcessor

        root = Path(directory).expanduser().resolve(strict=True)
        self.source = SentencePieceProcessor(model_file=str(root / "source.spm"))
        self.target = SentencePieceProcessor(model_file=str(root / "target.spm"))
        self.vocab = json.loads((root / "vocab.json").read_text())
        self.pieces = {identifier: token for token, identifier in self.vocab.items()}
        config = json.loads((root / "config.json").read_text())
        self.start = config["decoder_start_token_id"]
        self.end = config["eos_token_id"]
        self.unknown = self.vocab["<unk>"]
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.log_severity_level = 3
        self.encoder = ort.InferenceSession(
            str(root / "encoder_model_quantized.onnx"),
            options,
            providers=["CPUExecutionProvider"],
        )
        self.decoder = ort.InferenceSession(
            str(root / "decoder_model_quantized.onnx"),
            options,
            providers=["CPUExecutionProvider"],
        )

    @lru_cache(maxsize=256)
    def translate(self, query):
        import numpy as np

        words = self.source.encode(query, out_type=str)
        if len(words) > 96:
            return ""
        tokens = np.asarray(
            [[self.vocab.get(piece, self.unknown) for piece in words] + [self.end]],
            dtype=np.int64,
        )
        mask = np.ones_like(tokens)
        hidden = self.encoder.run(
            ["last_hidden_state"], {"input_ids": tokens, "attention_mask": mask}
        )[0]
        decoded = [self.start]
        for _ in range(64):
            scores = self.decoder.run(
                ["logits"],
                {
                    "input_ids": np.asarray([decoded], dtype=np.int64),
                    "encoder_attention_mask": mask,
                    "encoder_hidden_states": hidden,
                },
            )[0][0, -1]
            scores[self.start] = -np.inf
            token = int(scores.argmax())
            if token == self.end:
                break
            decoded.append(token)
        else:
            return ""
        text = self.target.decode(
            [self.pieces[i] for i in decoded[1:] if i != self.unknown]
        ).strip()
        if len(text) < 4 or "<unk>" in text:
            return ""
        return text


@lru_cache(maxsize=1)
def _load(directory):
    return RussianTranslator(directory)


def expand(query, directory):
    if not directory or len(query) > 500 or len(_RUSSIAN.findall(query)) < 3:
        return ""
    return _load(directory).translate(query)
