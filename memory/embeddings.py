"""Embedding contracts used by the durable local memory index.

The protocol deliberately keeps model work outside SQLite transactions.  The
hash embedder is deterministic and is used by M3 wiring tests; it is not a
semantic-quality model.  ``LocalE5Embedder`` is an optional M4 adapter and is
loaded lazily so Atlas remains usable without ML dependencies.
"""

from __future__ import annotations

import hashlib
import math
from typing import List, Protocol, Sequence


class EmbedderProtocol(Protocol):
    profile_id: str
    model_id: str
    dimensions: int

    def encode_query(self, text: str) -> List[float]: ...

    def encode_passage(self, text: str) -> List[float]: ...


def normalize_vector(values: Sequence[float]) -> List[float]:
    result = [float(v) for v in values]
    if not result or any(not math.isfinite(v) for v in result):
        raise ValueError("Embedding must contain finite values.")
    norm = math.sqrt(sum(v * v for v in result))
    if norm <= 0.0:
        raise ValueError("Embedding must have a non-zero norm.")
    return [v / norm for v in result]


class HashEmbedder:
    """Small deterministic fake embedder for contract and lifecycle tests."""

    def __init__(self, profile_id: str = "fake-hash-v1", dimensions: int = 32) -> None:
        if dimensions < 4:
            raise ValueError("dimensions must be at least 4")
        self.profile_id = profile_id
        self.model_id = "fake-hash-v1"
        self.dimensions = dimensions

    def _encode(self, text: str) -> List[float]:
        raw = str(text or "").strip()
        if not raw:
            raise ValueError("Cannot embed empty text.")
        values = [0.0] * self.dimensions
        tokens = raw.casefold().split()
        for token in tokens:
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            idx = int.from_bytes(digest[:4], "big") % self.dimensions
            sign = 1.0 if digest[4] & 1 else -1.0
            values[idx] += sign
        return normalize_vector(values)

    def encode_query(self, text: str) -> List[float]:
        return self._encode(text)

    def encode_passage(self, text: str) -> List[float]:
        return self._encode(text)


class LocalE5Embedder:
    """Optional sentence-transformers adapter for multilingual E5 models."""

    def __init__(
        self,
        model_id: str = "intfloat/multilingual-e5-small",
        *,
        profile_id: str = "local-e5-small-v1",
        dimensions: int = 384,
        max_chars: int = 8000,
    ) -> None:
        self.profile_id = profile_id
        self.model_id = model_id
        self.dimensions = dimensions
        self.max_chars = max_chars
        self._model = None

    def _get_model(self):
        if self._model is None:
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError as exc:  # pragma: no cover - environment dependent
                raise RuntimeError(
                    "Local semantic search requires the optional sentence-transformers extra."
                ) from exc
            self._model = SentenceTransformer(self.model_id)
        return self._model

    def _encode(self, prefix: str, text: str) -> List[float]:
        raw = str(text or "").strip()
        if not raw:
            raise ValueError("Cannot embed empty text.")
        if len(raw) > self.max_chars:
            raise ValueError(f"Embedding input exceeds {self.max_chars} characters.")
        vector = self._get_model().encode(
            [f"{prefix}: {raw}"], normalize_embeddings=True, convert_to_numpy=True
        )[0]
        values = [float(v) for v in vector.tolist()]
        if len(values) != self.dimensions:
            raise ValueError(f"Embedding dimension mismatch: expected {self.dimensions}, got {len(values)}")
        return normalize_vector(values)

    def encode_query(self, text: str) -> List[float]:
        return self._encode("query", text)

    def encode_passage(self, text: str) -> List[float]:
        return self._encode("passage", text)

