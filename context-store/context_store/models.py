"""The two small models of the document search. They run on the processor, without a network.

python -m context_store.models downloads them, which happens when the image is built.
"""

import hashlib
import os
import urllib.request
from pathlib import Path
from typing import Any, Protocol

import numpy as np

SIZE = 384
# The model was trained with this in front of questions, and with nothing in front of passages.
QUESTION = "Represent this sentence for searching relevant passages: "

_EMBED = "https://huggingface.co/Xenova/bge-small-en-v1.5/resolve/ea104dacec62c0de699686887e3f920caeb4f3e3"
_RANK = "https://huggingface.co/Xenova/ms-marco-MiniLM-L-6-v2/resolve/a09144355adeed5f58c8ed011d209bf8ee5a1fec"
_WORDS = "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66"
FILES = {
    "embed.json": (f"{_EMBED}/tokenizer.json", _WORDS),
    "embed.onnx": (
        f"{_EMBED}/onnx/model_quantized.onnx",
        "6c9c6101a956d62dfb5e7190c538226c0c5bb9cb27b651234b6df063ee7dbfe4",
    ),
    "rank.json": (f"{_RANK}/tokenizer.json", _WORDS),
    "rank.onnx": (
        f"{_RANK}/onnx/model_quantized.onnx",
        "e9d8ebf845c413e981c175bfe49a3bfa9b3dcce2a3ba54875ee5df5a58639fbe",
    ),
}


class Models(Protocol):
    def embed(self, texts: list[str]) -> list[list[float]]:
        """Texts that mean something similar get vectors that point the same way."""

    def embed_question(self, text: str) -> list[float]: ...

    def rank(self, question: str, texts: list[str]) -> list[float]:
        """How well each text answers the question. Slower than vectors, and better."""


class LocalModels:
    def __init__(self, folder: str) -> None:
        self._embed = _Network(Path(folder), "embed")
        self._rank = _Network(Path(folder), "rank")

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        first = self._embed.run(list(texts))[:, 0]
        return [
            [float(part) for part in row]
            for row in first / np.linalg.norm(first, axis=1, keepdims=True)
        ]

    def embed_question(self, text: str) -> list[float]:
        return self.embed([QUESTION + text])[0]

    def rank(self, question: str, texts: list[str]) -> list[float]:
        if not texts:
            return []
        return [float(row[0]) for row in self._rank.run([(question, text) for text in texts])]


class _Network:
    def __init__(self, folder: Path, name: str) -> None:
        # Not needed by anything else in here, and slow to load.
        import onnxruntime
        from tokenizers import Padding, Tokenizer, Truncation

        # More than 512 tokens do not fit into either model.
        self._limits: Any = {"padding": Padding(), "truncation": Truncation(512)}
        self._words = Tokenizer.from_file(str(folder / f"{name}.json")).compile()
        options = onnxruntime.SessionOptions()
        # Several cases ask at the same time.
        options.intra_op_num_threads = 2
        self._session = onnxruntime.InferenceSession(
            str(folder / f"{name}.onnx"), options, providers=["CPUExecutionProvider"]
        )
        self._takes = {each.name for each in self._session.get_inputs()}

    def run(self, texts: list[Any]) -> Any:
        found = self._words.encode_batch(texts, **self._limits)
        given = {
            "input_ids": [each.ids for each in found],
            "attention_mask": [each.attention_mask for each in found],
            "token_type_ids": [each.type_ids for each in found],
        }
        arrays = {n: np.array(v, dtype=np.int64) for n, v in given.items() if n in self._takes}
        return self._session.run(None, arrays)[0]


def download(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name, (url, expected) in FILES.items():
        path = folder / name
        if path.exists() and _hash(path.read_bytes()) == expected:
            continue
        with urllib.request.urlopen(url, timeout=120) as answer:
            content = answer.read()
        if _hash(content) != expected:
            raise SystemExit(f"{url} is not the file it was")
        path.write_bytes(content)
        print(f"wrote {path}")


def _hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


if __name__ == "__main__":
    download(Path(os.environ.get("MODELS_FOLDER") or "models"))
