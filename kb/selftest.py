"""Self-test for the knowledge base package (no Ollama required).

Run from the project root:

    python -m kb.selftest
"""
from __future__ import annotations

import os
import tempfile

from .answer import KnowledgeBase
from .ingest import chunk_text

COMPANY_DOC = (
    "Ela is the founder of Acme Widgets and the father of Nemo. "
    "Ela is 26 years old and works as the chief engineer.\n\n"
    "Acme Widgets builds small blue widgets. The company was founded in 2024 "
    "and its support policy promises a reply within two business days.\n\n"
    "The refund policy: customers may return a widget within 30 days if it is "
    "unused and in its original packaging. Shipping costs are not refunded.\n\n"
    "Workflow: an order is received, checked by the warehouse, shipped within "
    "48 hours, and confirmed to the customer by email."
)


class FakeLLM:
    """Deterministic stand-in for OllamaService."""

    def generate_full(self, prompt: str, system_prompt: str = "",
                      model=None, temperature=None) -> str:
        if "CHUNK_START" in prompt:
            return (
                '{"entities": ['
                '{"name": "Ela", "category": "Person", '
                '"summary": "Ela founded Acme Widgets, is the father of Nemo and is 26.", '
                '"fields": {"father": "Nemo", "age": "26", "role": "chief engineer"}}, '
                '{"name": "Acme Widgets", "category": "Company", '
                '"summary": "Acme Widgets builds small blue widgets.", '
                '"fields": {"policy": "support replies within two business days"}}'
                ']}'
            )
        return "Fake answer grounded in the context."

    def stream_generate(self, prompt: str, system_prompt: str = "",
                        model=None, temperature=None):
        yield "Ela is Nemo's father, "
        yield "is 26 years old and founded Acme Widgets."


def main() -> int:
    failures = []

    def check(cond, message):
        status = "PASS" if cond else "FAIL"
        print(f"  [{status}] {message}")
        if not cond:
            failures.append(message)

    print("kb selftest: chunking")
    long_text = "\n\n".join(f"Paragraph {i}: " + ("word " * 120) for i in range(6))
    chunks = chunk_text(long_text)
    check(len(chunks) > 1, "long text splits into several chunks")
    check(all(len(c) <= 1800 for c in chunks), "chunks stay bounded")

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "knowledge.db")
        # Unreachable Ollama URL forces the deterministic hashing embedder.
        kb = KnowledgeBase(db_path, ollama_url="http://127.0.0.1:1", llm=FakeLLM())
        kb.save_category("Person", [
            {"name": "father", "description": "Father's name"},
            {"name": "age", "description": "Age in years"},
            {"name": "role", "description": "Job title"},
        ])
        kb.save_category("Company", [{"name": "policy", "description": "Company policy"}])

        print("kb selftest: ingest text + extraction")
        result = kb.add_text("Company handbook", COMPANY_DOC)
        check(not result["skipped"], "text document stored")
        check(result["chunks"] >= 1, "document stored as chunk(s)")
        check(kb.db.count_chunks() == result["chunks"], "chunk count matches the DB")
        check(kb.embed_mode.startswith("hash:"), "hash fallback embedder active")

        print("kb selftest: entity resolution")
        details = kb.resolve("Ela")
        check(details is not None, "'Ela' resolves to an entity")
        if details:
            fields = {f["field"]: f["value"] for f in details["fields"]}
            check(fields.get("father") == "Nemo", "father field = Nemo")
            check(fields.get("age") == "26", "age field = 26")
            check(details["category"] == "Person", "category = Person")
            check(details["fields"][0]["field"] == "father",
                  "fields follow the category's defined order")
            check(bool(details["sources"]), "source chunk recorded")
        check(kb.resolve("Ela's") is not None, "possessive form still resolves")
        check(kb.resolve("zeppelin") is None, "unrelated word does not resolve")

        print("kb selftest: hybrid search + RAG answer")
        hits = kb.search_chunks("refund policy")
        check(bool(hits), "keyword/vector search finds the refund policy")
        answer = kb.ask("What is the refund policy?")
        check(answer == "Ela is Nemo's father, is 26 years old and founded Acme Widgets.",
              "ask() streams the LLM answer")

        print("kb selftest: file ingest + duplicate detection")
        txt_path = os.path.join(tmp, "notes.txt")
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write("Mira leads the design team. Mira reports to Ela.")
        first = kb.add_file(txt_path)
        second = kb.add_file(txt_path)
        check(not first["skipped"], "txt file ingested")
        check(second["skipped"] and second["reason"] == "duplicate",
              "same file is not ingested twice")

        print("kb selftest: database file")
        check(os.path.exists(db_path), "knowledge.db exists on disk")
        stats = kb.stats()
        check(stats["documents"] == 2, "two documents in the DB")
        check(stats["entities"] >= 2, "entities stored in the DB")
        kb.db.close()

    print()
    if failures:
        print(f"FAILED: {len(failures)} check(s) failed")
        return 1
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
