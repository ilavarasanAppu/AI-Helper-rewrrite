"""Embedding backend for the knowledge base.

Preferred: a local Ollama embedding model (auto-detected from ``/api/tags``).
Fallback: a deterministic hashing embedder (character n-grams, signed hashing)
so the knowledge base works with zero model downloads and no network.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
import zlib
from typing import Optional

import numpy as np

HASH_DIM = 384

# Preferred embedding model family names, in priority order.
_PREFERRED = (
    "nomic-embed-text",
    "mxbai-embed-large",
    "embeddinggemma",
    "snowflake-arctic-embed",
    "bge-m3",
    "all-minilm",
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")


# ── hashing fallback ─────────────────────────────────────────────
def _hash_embed(text: str, dim: int = HASH_DIM) -> np.ndarray:
    """Deterministic signed hashing of word unigrams + char 3-grams."""
    vec = np.zeros(dim, dtype=np.float32)
    tokens = _TOKEN_RE.findall(text.lower())
    grams = ["w:" + t for t in tokens]
    joined = " " + " ".join(tokens) + " "
    for i in range(len(joined) - 2):
        grams.append("c:" + joined[i:i + 3])
    for gram in grams:
        h = zlib.crc32(gram.encode("utf-8"))
        idx = h % dim
        sign = 1.0 if (h >> 16) & 1 else -1.0
        vec[idx] += sign
    norm = float(np.linalg.norm(vec))
    if norm > 0:
        vec /= norm
    return vec


def _normalize(vec: np.ndarray) -> np.ndarray:
    vec = np.asarray(vec, dtype=np.float32)
    norm = float(np.linalg.norm(vec))
    return vec / norm if norm > 0 else vec


class Embedder:
    """Embeds text either with an Ollama embed model or the hashing fallback."""

    def __init__(self, ollama_url: str = "http://localhost:11434",
                 model_override: str = "", timeout: int = 3):
        self.ollama_url = (ollama_url or "").rstrip("/")
        self.model_override = (model_override or "").strip()
        self.timeout = timeout
        self.model: Optional[str] = None
        self._detected = False
        self._failed_models: set[str] = set()

    # ── detection ───────────────────────────────────────────────
    def _list_models(self) -> list[str]:
        if not self.ollama_url:
            return []
        try:
            req = urllib.request.Request(self.ollama_url + "/api/tags")
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            return [m.get("name", "") for m in data.get("models", []) if m.get("name")]
        except (urllib.error.URLError, OSError, ValueError):
            return []

    def _pick_model(self, available: list[str]) -> Optional[str]:
        if self.model_override:
            # Accept both exact names and family prefixes ("nomic-embed-text").
            for name in available:
                if name == self.model_override or name.startswith(self.model_override):
                    return name
            return self.model_override  # let the server decide / fail clearly
        lowered = [n.lower() for n in available]
        for pref in _PREFERRED:
            for name, low in zip(available, lowered):
                if pref in low and name not in self._failed_models:
                    return name
        for name, low in zip(available, lowered):
            if "embed" in low and name not in self._failed_models:
                return name
        return None

    def detect(self) -> str:
        """Resolve the embedding mode. Returns 'ollama:<model>' or 'hash:<dim>'."""
        if self._detected:
            return self.mode
        self.model = self._pick_model(self._list_models())
        self._detected = True
        return self.mode

    @property
    def mode(self) -> str:
        if self.model:
            return f"ollama:{self.model}"
        return f"hash:{HASH_DIM}"

    @property
    def dim(self) -> int:
        return getattr(self, "_dim", 0)

    # ── embedding ──────────────────────────────────────────────
    def _http_embed(self, texts: list[str]) -> Optional[list[np.ndarray]]:
        """Try modern /api/embed, then legacy /api/embeddings. None on failure."""
        base = self.ollama_url
        if not base or not self.model:
            return None
        payload = json.dumps({"model": self.model, "input": texts}).encode("utf-8")
        try:
            req = urllib.request.Request(
                base + "/api/embed", data=payload,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            embs = data.get("embeddings") or []
            if len(embs) == len(texts):
                return [np.asarray(e, dtype=np.float32) for e in embs]
        except (urllib.error.URLError, OSError, ValueError):
            pass
        # legacy endpoint: one prompt at a time
        out = []
        try:
            for text in texts:
                payload = json.dumps({"model": self.model, "prompt": text}).encode("utf-8")
                req = urllib.request.Request(
                    base + "/api/embeddings", data=payload,
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=60) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
                emb = data.get("embedding")
                if not emb:
                    return None
                out.append(np.asarray(emb, dtype=np.float32))
            return out
        except (urllib.error.URLError, OSError, ValueError):
            return None

    def embed_texts(self, texts: list[str]) -> np.ndarray:
        """Embed a batch of texts; returns an (n, dim) float32 matrix, L2-normalized."""
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        self.detect()
        vectors: Optional[list[np.ndarray]] = None
        if self.model:
            vectors = self._http_embed(texts)
            if vectors is None:
                # Disable this model for the rest of the session; use fallback.
                self._failed_models.add(self.model)
                self.model = None
        if vectors is None:
            vectors = [_hash_embed(t) for t in texts]
        matrix = np.vstack([_normalize(v) for v in vectors]).astype(np.float32)
        self._dim = matrix.shape[1]
        return matrix

    def embed_one(self, text: str) -> np.ndarray:
        matrix = self.embed_texts([text])
        return matrix[0] if len(matrix) else np.zeros(HASH_DIM, dtype=np.float32)
