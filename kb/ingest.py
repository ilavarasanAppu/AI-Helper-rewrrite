"""Document parsing and chunking for the knowledge base.

Supported inputs: PDF, DOCX, and plain text formats (txt, md, json, csv, log,
rst...). Everything stays local - no file ever leaves the machine.
"""
from __future__ import annotations

import hashlib
import os
import re
from typing import Callable, Optional

MAX_TEXT_CHARS = 2_000_000  # hard cap per document (~2 MB of text)

SUPPORTED_EXTS = {
    ".pdf", ".docx", ".txt", ".md", ".markdown", ".json", ".csv",
    ".log", ".rst", ".tsv", ".xml", ".yaml", ".yml",
}

TARGET_CHARS = 900
OVERLAP_CHARS = 150
MAX_CHUNK_CHARS = 1600

ProgressFn = Optional[Callable[[str, float], None]]


def _report(progress: ProgressFn, message: str, frac: float) -> None:
    if progress:
        try:
            progress(message, frac)
        except Exception:
            pass


# ── parsing ─────────────────────────────────────────────────────
def _parse_pdf(path: str) -> str:
    try:
        from pypdf import PdfReader
        reader = PdfReader(path)
        pages = [(page.extract_text() or "") for page in reader.pages]
        text = "\n\n".join(pages)
        if text.strip():
            return text
    except Exception:
        pass
    # fallback parser
    from pdfminer.high_level import extract_text  # type: ignore
    return extract_text(path)


def _parse_docx(path: str) -> str:
    from docx import Document  # type: ignore
    doc = Document(path)
    parts = [p.text for p in doc.paragraphs if p.text and p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def _parse_text(path: str) -> str:
    with open(path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8", "utf-8-sig", "utf-16", "latin-1"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, UnicodeError):
            continue
    return raw.decode("utf-8", "replace")


def parse_file(path: str) -> tuple[str, str]:
    """Parse a file into (text, kind). Raises ValueError for unsupported files."""
    ext = os.path.splitext(path)[1].lower()
    if ext not in SUPPORTED_EXTS:
        raise ValueError(
            f"Unsupported file type '{ext or path}'. "
            f"Supported: {', '.join(sorted(SUPPORTED_EXTS))}"
        )
    if ext == ".pdf":
        text, kind = _parse_pdf(path), "pdf"
    elif ext == ".docx":
        text, kind = _parse_docx(path), "docx"
    else:
        text, kind = _parse_text(path), ext.lstrip(".") or "text"
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS]
    return text, kind


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


# ── chunking ────────────────────────────────────────────────────
def _split_long(paragraph: str, max_len: int) -> list[str]:
    """Hard-split an over-long paragraph on sentence/space boundaries."""
    pieces = []
    while len(paragraph) > max_len:
        cut = paragraph.rfind(". ", 0, max_len)
        if cut < max_len // 2:
            cut = paragraph.rfind(" ", 0, max_len)
        if cut < max_len // 2:
            cut = max_len
        else:
            cut += 1
        pieces.append(paragraph[:cut].strip())
        paragraph = paragraph[cut:].strip()
    if paragraph:
        pieces.append(paragraph)
    return pieces


def chunk_text(text: str, target: int = TARGET_CHARS,
               overlap: int = OVERLAP_CHARS,
               max_len: int = MAX_CHUNK_CHARS) -> list[str]:
    """Paragraph-aware chunking with overlap between consecutive chunks."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        return []

    paragraphs: list[str] = []
    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        if not para:
            continue
        if len(para) > max_len:
            paragraphs.extend(_split_long(para, max_len))
        else:
            paragraphs.append(para)

    chunks: list[str] = []
    buf = ""
    for para in paragraphs:
        candidate = f"{buf}\n\n{para}" if buf else para
        if len(candidate) > target and buf:
            chunks.append(buf.strip())
            # start next chunk with a tail overlap of the previous one
            tail = buf[-overlap:].lstrip() if overlap else ""
            buf = f"{tail}\n\n{para}" if tail else para
        else:
            buf = candidate
    if buf.strip():
        chunks.append(buf.strip())
    return chunks
