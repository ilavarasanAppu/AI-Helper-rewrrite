# Design: Knowledge Base (small local RAG) for Win AI Helper

Status: approved 2026-12-22

## Understanding summary
- Add a local knowledge base: ingest text, PDF and document files, chunk, embed, store in one DB file.
- Click/select a word anywhere in Windows -> popup with the complete stored details for that entity.
- Categories define their own detail fields (variables), e.g. Person: father, age, role.
- Additive feature: existing behavior stays untouched.

## Decisions (decision log)
| Decision | Alternatives | Why |
|---|---|---|
| Single SQLite file `knowledge.db` | Chroma, FAISS index files | One portable/viewable DB file; stdlib; matches "show as db file" |
| Brute-force numpy cosine | sqlite-vec / ANN | YAGNI: personal KB is small; ms-level at this scale |
| Ollama embeddings, auto-detected embed model, hash fallback | sentence-transformers | Matches local stack; fallback keeps it working with zero downloads |
| Entity-first resolution, LLM only on demand | LLM on every selection | Instant popup for known words; no latency/cost for others |
| Additive hooks (tray item + 2-line guard in selection handlers) | Standalone second app | User chose additive; reuses existing global selection monitor |
| Non-focus-stealing popup | Normal dialog | Same UX as the existing nearby suggestion bar |

## Files
New: `kb/db.py`, `kb/ingest.py`, `kb/embed.py`, `kb/extract.py`, `kb/search.py`, `kb/answer.py`, `kb/selftest.py`, `kb_window.py`.
Additive hooks: tray action in `main.py`; guard lines in selection/copy handlers; `knowledge.db` in `.gitignore`; `pypdf`, `python-docx` in `requirements.txt`.

## Schema (knowledge.db)
- meta(key, value)
- categories(id, name, fields_json)  -- fields: [{"name","description"}]
- documents(id, title, source_path, kind, sha256 UNIQUE, added_at, char_count)
- chunks(id, doc_id, seq, text, embedding BLOB float32)
- chunks_fts USING fts5(text, content='chunks', content_rowid='id')
- entities(id, name, norm_name UNIQUE, category_id, summary, created_at)
- entity_fields(id, entity_id, field, value, chunk_id, created_at)

## Pipelines
Ingest: parse (pypdf/python-docx/text) -> paragraph-aware chunk ~900 chars/150 overlap -> embed in batches -> insert -> LLM entity extraction per chunk (background, progress, resumable) -> merge into entities/entity_fields with chunk provenance.

Resolve(selection): normalize -> exact entity -> contains match (single word) -> difflib fuzzy >= 0.82 -> else hybrid search closest matches + optional `Ask KB` full RAG answer (top-5 chunks + grounded prompt).

Ask KB: cosine over normalized vectors + FTS5 keyword results merged -> top-k -> Ollama answer grounded in context only.

## Edge cases
- No embed model -> hash fallback (char 3-gram TF, 384 dims, L2 normalized); mode stored in meta.
- Embedding model/dim change -> warn + offer re-embed.
- Ollama down at ingest -> chunks saved, extraction pending, re-extract button.
- Duplicate file (sha256) -> skipped.
- Long/multi-word selections -> no entity popup (normal suggestion bar continues).
- Per-file text cap (2 MB) with message.
