"""KnowledgeBase facade: ingest, entity resolution and RAG answers.

One object used by the UI and by the selection popup:

    kb = KnowledgeBase("knowledge.db", llm=ollama_service)
    kb.add_file(r"C:\\docs\\company.pdf")
    kb.resolve("Ela")      -> popup details (or None)
    kb.ask("Who is Ela?")   -> grounded answer
"""
from __future__ import annotations

import json
import os
from typing import Callable, Optional

from .db import KnowledgeDB
from .embed import Embedder
from .extract import EntityExtractor
from .ingest import chunk_text, file_sha256, parse_file
from .search import HybridSearch, normalize_name

ProgressFn = Optional[Callable[[str, float], None]]

EMBED_BATCH = 16


def _report(progress: ProgressFn, message: str, frac: float) -> None:
    if progress:
        try:
            progress(message, frac)
        except Exception:
            pass


class KnowledgeBase:
    def __init__(self, db_path: str, ollama_url: str = "http://localhost:11434",
                 llm=None, config: Optional[dict] = None):
        self.config = config or {}
        self.db = KnowledgeDB(db_path)
        self.embedder = Embedder(
            ollama_url=ollama_url,
            model_override=self.config.get("kb_embed_model", ""),
        )
        self.search = HybridSearch(self.db, self.embedder)
        self.llm = llm
        self.extractor = EntityExtractor(llm)

    # ── info ────────────────────────────────────────────────────
    @property
    def db_path(self) -> str:
        return self.db.path

    @property
    def embed_mode(self) -> str:
        return self.embedder.detect()

    @property
    def stored_embed_mode(self) -> Optional[str]:
        return self.db.meta_get("kb.embed_mode")

    @property
    def embed_mismatch(self) -> bool:
        stored = self.stored_embed_mode
        return bool(stored) and stored != self.embed_mode and self.db.count_chunks() > 0

    def _sync_embed_meta(self) -> None:
        mode = self.embed_mode
        stored = self.stored_embed_mode
        if stored is None:
            self.db.meta_set("kb.embed_mode", mode)
        elif stored != mode:
            self.db.meta_set("kb.embed_pending_mode", mode)

    # ── categories ─────────────────────────────────────────────
    def list_categories(self) -> list[dict]:
        return self.db.list_categories()

    def save_category(self, name: str, fields: list[dict]) -> int:
        clean = []
        for f in fields or []:
            field_name = str(f.get("name") or "").strip()
            if field_name:
                clean.append({
                    "name": field_name,
                    "description": str(f.get("description") or "").strip(),
                })
        return self.db.upsert_category(name.strip(), clean)

    def delete_category(self, category_id: int) -> None:
        self.db.delete_category(category_id)

    def _category_map(self) -> dict[str, int]:
        return {c["name"].lower(): c["id"] for c in self.db.list_categories()}

    def _other_category(self) -> int:
        return self.db.upsert_category("Other", [])

    # ── ingest ────────────────────────────────────────────────
    def add_file(self, path: str, progress: ProgressFn = None,
                 extract: bool = True) -> dict:
        _report(progress, f"Reading {os.path.basename(path)}…", 0.02)
        sha = file_sha256(path)
        existing = self.db.document_by_hash(sha)
        if existing:
            return {"skipped": True, "reason": "duplicate",
                    "doc_id": existing["id"], "title": existing["title"]}
        text, kind = parse_file(path)
        if not text.strip():
            return {"skipped": True, "reason": "empty", "title": os.path.basename(path)}
        title = os.path.basename(path)
        doc_id = self.db.add_document(title, path, kind, sha, len(text))
        self._store_chunks(doc_id, text, progress, base=0.05, span=0.45)
        extracted = 0
        if extract and self.extractor.available:
            _report(progress, "Extracting entities…", 0.5)
            extracted = self._extract_document(doc_id, progress, base=0.5, span=0.5)
        _report(progress, "Done", 1.0)
        return {"skipped": False, "doc_id": doc_id, "title": title, "kind": kind,
                "chars": len(text), "chunks": self.db.count_chunks(doc_id),
                "extracted_entities": extracted}

    def add_text(self, title: str, text: str, progress: ProgressFn = None,
                 extract: bool = True) -> dict:
        title = (title or "Text note").strip() or "Text note"
        if not text or not text.strip():
            return {"skipped": True, "reason": "empty", "title": title}
        doc_id = self.db.add_document(title, "", "text", None, len(text))
        self._store_chunks(doc_id, text, progress, base=0.05, span=0.45)
        extracted = 0
        if extract and self.extractor.available:
            _report(progress, "Extracting entities…", 0.5)
            extracted = self._extract_document(doc_id, progress, base=0.5, span=0.5)
        _report(progress, "Done", 1.0)
        return {"skipped": False, "doc_id": doc_id, "title": title, "kind": "text",
                "chars": len(text), "chunks": self.db.count_chunks(doc_id),
                "extracted_entities": extracted}

    def _store_chunks(self, doc_id: int, text: str, progress: ProgressFn,
                      base: float, span: float) -> None:
        chunks = chunk_text(text)
        total = max(1, len(chunks))
        self._sync_embed_meta()
        for start in range(0, len(chunks), EMBED_BATCH):
            batch = chunks[start:start + EMBED_BATCH]
            vectors = self.embedder.embed_texts(batch)
            items = [
                (start + i, chunk, vectors[i].tobytes() if i < len(vectors) else None)
                for i, chunk in enumerate(batch)
            ]
            self.db.add_chunks(doc_id, items)
            _report(progress,
                    f"Embedding chunks {min(start + len(batch), total)}/{total}…",
                    base + span * min(1.0, (start + len(batch)) / total))

    # ── entity extraction ─────────────────────────────────────
    def _extract_document(self, doc_id: int, progress: ProgressFn,
                          base: float, span: float) -> int:
        categories = self.db.list_categories()
        cat_map = {c["name"].lower(): c["id"] for c in categories}
        other_id: Optional[int] = None
        rows = self.db.query(
            "SELECT id, text FROM chunks WHERE doc_id=? ORDER BY seq", (doc_id,)
        )
        total = max(1, len(rows))
        count = 0
        for idx, row in enumerate(rows):
            found = self.extractor.extract(row["text"], categories)
            for item in found:
                cat_id = cat_map.get(item["category"].lower())
                if cat_id is None:
                    if other_id is None:
                        other_id = self._other_category()
                    cat_id = other_id
                self._merge_entity(item, cat_id, row["id"])
                count += 1
            _report(progress, f"Extracting entities {idx + 1}/{total}…",
                    base + span * (idx + 1) / total)
        return count

    def _merge_entity(self, item: dict, category_id: int, chunk_id: int) -> None:
        norm = normalize_name(item["name"])
        if not norm:
            return
        entity_id, created = self.db.upsert_entity(
            item["name"], norm, category_id, item.get("summary", "")
        )
        if not created:
            existing = self.db.entity_by_norm(norm)
            summary = (existing["summary"] or "") if existing else ""
            fresh = (item.get("summary") or "").strip()
            if fresh and fresh.lower() not in summary.lower():
                merged = (summary + " " + fresh).strip()[:1500]
                self.db.update_entity(entity_id, summary=merged)
        for field, value in (item.get("fields") or {}).items():
            self.db.set_entity_field(entity_id, field, value, chunk_id)

    def reextract_document(self, doc_id: Optional[int] = None,
                           progress: ProgressFn = None) -> int:
        if not self.extractor.available:
            raise RuntimeError("No AI model available for extraction.")
        if doc_id is not None:
            return self._extract_document(doc_id, progress, 0.0, 1.0)
        total, done = 0, 0
        docs = self.db.list_documents()
        for doc in docs:
            total += self._extract_document(
                doc["id"], progress, done / max(1, len(docs)), 1.0 / max(1, len(docs))
            )
            done += 1
        return total

    def reembed_all(self, progress: ProgressFn = None) -> int:
        """Recompute every chunk embedding with the current embedder mode."""
        rows = self.db.query("SELECT id, text FROM chunks ORDER BY id")
        total = max(1, len(rows))
        self.db.meta_set("kb.embed_mode", self.embed_mode)
        self.db.meta_set("kb.embed_pending_mode", "")
        for start in range(0, len(rows), EMBED_BATCH):
            batch = rows[start:start + EMBED_BATCH]
            vectors = self.embedder.embed_texts([r["text"] for r in batch])
            for row, vec in zip(batch, vectors):
                self.db.write("UPDATE chunks SET embedding=? WHERE id=?",
                              (vec.tobytes(), row["id"]))
            _report(progress, f"Re-embedding {min(start + len(batch), total)}/{total}…",
                    min(1.0, (start + len(batch)) / total))
        return len(rows)

    # ── resolution (selection -> details popup) ───────────────
    def resolve(self, selection: str) -> Optional[dict]:
        """Resolve a selected word/phrase to full entity details, or None."""
        hit = self.search.find_entity(selection)
        if not hit:
            return None
        entity = hit["entity"]
        fields = self.db.entity_fields(entity["id"])
        sources = self.db.entity_sources(entity["id"])

        field_order: list[str] = []
        row = self.db.query_one("SELECT fields_json FROM categories WHERE id=?",
                                (entity["category_id"],))
        if row:
            try:
                field_order = [f.get("name") for f in json.loads(row["fields_json"])
                               if f.get("name")]
            except (ValueError, TypeError):
                field_order = []
        values = {f["field"]: f["value"] for f in fields}
        ordered = [{"field": name, "value": values.pop(name)}
                   for name in field_order if name in values]
        ordered += [{"field": k, "value": v} for k, v in values.items()]

        return {
            "kind": "entity",
            "id": entity["id"],
            "name": entity["name"],
            "category": entity["category"] or "Uncategorized",
            "summary": entity["summary"] or "",
            "fields": ordered,
            "sources": [
                {"title": s["title"] or "Untitled", "snippet": (s["text"] or "")[:220]}
                for s in sources
            ],
            "match": hit["match"],
        }

    def search_chunks(self, query: str, top_k: int = 5) -> list[dict]:
        return self.search.search(query, top_k=top_k)

    # ── RAG answers ──────────────────────────────────────────
    def _rag_prompt(self, question: str, top_k: int = 5) -> tuple[str, str, list[dict]]:
        results = self.search.search(question, top_k=top_k)
        context = "\n\n".join(
            f"[{i + 1}] ({r['title']})\n{r['text']}" for i, r in enumerate(results)
        )
        system = (
            "You are a helpful assistant answering from the user's private "
            "knowledge base. Use ONLY the provided context. If the context does "
            "not contain the answer, say you don't know and suggest what to add. "
            "Be concise."
        )
        prompt = (
            f"CONTEXT:\n{context or '(no matching documents)'}\n\n"
            f"QUESTION: {question}\n\nAnswer using only the context above."
        )
        return system, prompt, results

    def ask(self, question: str, top_k: int = 5) -> str:
        return "".join(self.ask_stream(question, top_k=top_k))

    def ask_stream(self, question: str, top_k: int = 5):
        system, prompt, results = self._rag_prompt(question, top_k=top_k)
        if not results:
            yield "Nothing in the knowledge base matches that question yet. Add a document first."
            return
        if self.llm is None or not hasattr(self.llm, "stream_generate"):
            yield "\n\n".join(f"• {r['title']}: {r['text'][:400]}" for r in results)
            return
        yield from self.llm.stream_generate(prompt, system_prompt=system, temperature=0.2)

    # ── maintenance ─────────────────────────────────────────
    def delete_document(self, doc_id: int) -> None:
        self.db.delete_document(doc_id)

    def stats(self) -> dict:
        return self.db.stats()
