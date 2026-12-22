"""LLM-based entity & field extraction for the knowledge base.

Takes a document chunk plus the user-defined category schema
(e.g. Person -> [father, age, role]) and returns structured entities.
The LLM is any object exposing ``generate_full(prompt, system_prompt=...)``
(the app's OllamaService satisfies this); tests can pass a fake.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

_SYSTEM = (
    "You are an information extraction engine. You read a document chunk and "
    "extract named entities (people, companies, products, policies, projects...) "
    "with their details. Return ONLY a JSON object - no markdown fences, no "
    "explanation, no extra text."
)

_RULES = (
    "Rules:\n"
    "- Only extract entities that are explicitly named in the text.\n"
    "- Use ONLY the categories listed above (case-sensitive). If an entity fits "
    "no category, use \"Other\".\n"
    "- Fields must come from that category's field list. If the text reveals a "
    "detail that has no matching field, append it to \"notes\" as 'label: value'.\n"
    "- Values must be short (a name, number, date or one short phrase) and copied "
    "from the text; never invent details.\n"
    "- \"summary\" is ONE short sentence describing the entity.\n"
    "- Merge duplicate mentions of the same entity into one object.\n"
    "- If nothing is worth extracting, return {\"entities\": []}."
)


def _schema_text(categories: list[dict]) -> str:
    lines = []
    for cat in categories:
        fields = cat.get("fields") or []
        field_names = [f.get("name", "").strip() for f in fields if f.get("name")]
        descr = "; ".join(
            f"{f.get('name')} ({f.get('description')})" if f.get("description") else f.get("name", "")
            for f in fields if f.get("name")
        )
        lines.append(f"- {cat.get('name', 'Other')}: {', '.join(field_names) or '(no fields)'}"
                     + (f"  [{descr}]" if descr else ""))
    return "\n".join(lines) if lines else "- Other: (no fields)"


def build_prompt(text: str, categories: list[dict]) -> str:
    return (
        "Categories and fields:\n"
        f"{_schema_text(categories)}\n\n"
        "Document chunk:\n"
        f"<<<CHUNK_START>>>\n{text}\n<<<CHUNK_END>>>\n\n"
        "Return exactly this JSON shape:\n"
        '{"entities": [{"name": "...", "category": "...", '
        '"summary": "...", "fields": {"field": "value"}, "notes": "..."}]}\n\n'
        f"{_RULES}"
    )


def parse_response(raw: str) -> list[dict]:
    """Leniently parse the LLM answer into a validated entity list."""
    if not raw:
        return []
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end <= start:
        return []
    try:
        data = json.loads(raw[start:end + 1])
    except ValueError:
        return []
    items = data.get("entities") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []

    cleaned: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name or len(name) > 120:
            continue
        norm = name.lower()
        if norm in seen:
            continue
        seen.add(norm)
        fields = item.get("fields")
        clean_fields: dict[str, str] = {}
        if isinstance(fields, dict):
            for key, value in fields.items():
                key = str(key).strip()
                value = str(value).strip()
                if key and value and value.lower() not in ("unknown", "n/a", "none", "null"):
                    clean_fields[key] = value[:500]
        notes = item.get("notes")
        if isinstance(notes, str) and notes.strip():
            clean_fields.setdefault("notes", notes.strip()[:500])
        cleaned.append({
            "name": name,
            "category": str(item.get("category") or "Other").strip() or "Other",
            "summary": str(item.get("summary") or "").strip()[:600],
            "fields": clean_fields,
        })
    return cleaned


class EntityExtractor:
    """Extracts entities from a chunk using the configured LLM."""

    def __init__(self, llm: Optional[Any] = None):
        self.llm = llm

    @property
    def available(self) -> bool:
        return self.llm is not None and hasattr(self.llm, "generate_full")

    def extract(self, text: str, categories: list[dict]) -> list[dict]:
        if not self.available or not text.strip():
            return []
        prompt = build_prompt(text, categories)
        try:
            raw = self.llm.generate_full(
                prompt, system_prompt=_SYSTEM, temperature=0.0
            )
        except Exception:
            return []
        return parse_response(raw)
