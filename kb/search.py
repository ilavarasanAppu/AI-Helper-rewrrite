"""Hybrid retrieval and entity resolution for the knowledge base.

- Vector search: cosine similarity over the stored embeddings (brute force,
  perfectly fine for a personal knowledge base).
- Keyword search: SQLite FTS5.
- Entity resolution: exact -> contains -> fuzzy match of a selected word
  against stored entity names.
"""
from __future__ import annotations

import difflib
import re
from typing import Optional

import numpy as np

from .embed import Embedder
from .db import KnowledgeDB

_PUNCT_RE = re.compile(r"[^\w\s]+")
_SPACE_RE = re.compile(r"\s+")
_POSSESSIVE_RE = re.compile(r"[''`]s\b", re.IGNORECASE)


def normalize_name(text: str) -> str:
    """Lowercase, strip punctuation/possessives, collapse whitespace."""
    text = _POSSESSIVE_RE.sub("", text or "")
    text = _PUNCT_RE.sub(" ", text.lower())
    return _SPACE_RE.sub(" ", text).strip()


def _fts_match_query(text: str) -> str:
    """Turn free text into a safe FTS5 expression (OR of quoted tokens)."""
    tokens = [t for t in re.findall(r"\w+", text.lower()) if len(t) > 1]
    if not tokens:
        return ""
    return " OR ".join(f'"{t}"' for t in tokens[:12])


class HybridSearch:
    def __init__(self, db: KnowledgeDB, embedder: Embedder):
        self.db = db
        self.embedder = embedder
        self._ids: Optional[np.ndarray] = None
        self._matrix: Optional[np.ndarray] = None
        self._version = -1

    # ── vector index (in memory, invalidated on writes) ────────
    def _ensure_matrix(self) -> None:
        if self._matrix is not None and self._version == self.db.version:
            return
        rows = self.db.all_embeddings()
        if not rows:
            self._ids, self._matrix, self._version = None, None, self.db.version
            return
        ids, vectors = [], []
        for row in rows:
            try:
                vec = np.frombuffer(row["embedding"], dtype=np.float32)
            except (TypeError, ValueError):
                continue
            if vec.size == 0:
                continue
            ids.append(row["id"])
            vectors.append(vec)
        if not vectors:
            self._ids, self._matrix, self._version = None, None, self.db.version
            return
        dim = min(v.size for v in vectors)
        self._ids = np.asarray(ids, dtype=np.int64)
        self._matrix = np.vstack([v[:dim] for v in vectors])
        self._version = self.db.version

    def vector_search(self, text: str, top_k: int = 5) -> list[tuple[int, float]]:
        self._ensure_matrix()
        if self._matrix is None or self._ids is None:
            return []
        query = self.embedder.embed_one(text)
        if query.size == 0:
            return []
        dim = min(query.size, self._matrix.shape[1])
        scores = self._matrix[:, :dim] @ query[:dim]
        order = np.argsort(-scores)[:top_k]
        return [(int(self._ids[i]), float(scores[i])) for i in order]

    def keyword_search(self, text: str, top_k: int = 5) -> list[tuple[int, float]]:
        match = _fts_match_query(text)
        if not match:
            return []
        try:
            rows = self.db.search_fts(match, limit=top_k * 2)
        except Exception:
            return []
        # bm25 rank: lower is better -> convert to a descending score
        return [(int(r["id"]), -float(r["rank"])) for r in rows[:top_k]]

    def search(self, text: str, top_k: int = 5) -> list[dict]:
        """Hybrid search with reciprocal-rank fusion; returns chunks with metadata."""
        if not text or not text.strip():
            return []
        fused: dict[int, float] = {}
        for rank, (chunk_id, _score) in enumerate(self.vector_search(text, top_k=top_k * 2)):
            fused[chunk_id] = fused.get(chunk_id, 0.0) + 1.0 / (60 + rank)
        for rank, (chunk_id, _score) in enumerate(self.keyword_search(text, top_k=top_k * 2)):
            fused[chunk_id] = fused.get(chunk_id, 0.0) + 1.0 / (60 + rank)
        if not fused:
            return []
        ordered = sorted(fused.items(), key=lambda kv: -kv[1])[:top_k]
        rows = {r["id"]: r for r in self.db.chunks_by_ids([cid for cid, _ in ordered])}
        results = []
        for chunk_id, score in ordered:
            row = rows.get(chunk_id)
            if row is None:
                continue
            results.append({
                "chunk_id": chunk_id,
                "doc_id": row["doc_id"],
                "title": row["title"] or "Untitled",
                "text": row["text"],
                "score": score,
            })
        return results

    # ── entity resolution ──────────────────────────────────────
    def find_entity(self, selection: str) -> Optional[dict]:
        """Resolve a selected word/phrase to the best matching entity.

        Returns {'entity': row, 'match': 'exact'|'contains'|'fuzzy'} or None.
        """
        norm = normalize_name(selection)
        if not norm or len(norm) > 80:
            return None
        row = self.db.entity_by_norm(norm)
        if row:
            return {"entity": row, "match": "exact"}

        names = [(r["norm_name"], r) for r in self.db.entity_names()]
        if not names:
            return None

        # 'contains' only makes sense for short selections / single words.
        if len(norm.split()) <= 3:
            candidates = [
                (n, r) for n, r in names
                if n and (norm in n.split() or n in norm.split() or
                          (len(norm) >= 3 and (n.startswith(norm) or norm.startswith(n))))
            ]
            if candidates:
                n, r = min(candidates, key=lambda nr: abs(len(nr[0]) - len(norm)))
                entity = self.db.entity_by_norm(n)
                if entity:
                    return {"entity": entity, "match": "contains"}

        close = difflib.get_close_matches(
            norm, [n for n, _ in names], n=1, cutoff=0.82
        )
        if close:
            entity = self.db.entity_by_norm(close[0])
            if entity:
                return {"entity": entity, "match": "fuzzy"}
        return None
