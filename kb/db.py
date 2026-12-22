"""SQLite storage layer for the local knowledge base (single .db file).

Every table lives in one portable SQLite database so the whole knowledge
base can be copied, backed up or inspected with any SQLite viewer.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Iterable, Optional

# Bump when the schema below changes in an incompatible way.
SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS categories (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE COLLATE NOCASE,
    fields_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS documents (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    title      TEXT NOT NULL,
    source_path TEXT,
    kind       TEXT,
    sha256     TEXT UNIQUE,
    added_at   TEXT NOT NULL,
    char_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS chunks (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id    INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    seq       INTEGER NOT NULL,
    text      TEXT NOT NULL,
    embedding BLOB
);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    text, content='chunks', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO chunks_fts(rowid, text) VALUES (new.id, new.text);
END;

CREATE TABLE IF NOT EXISTS entities (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    norm_name   TEXT NOT NULL UNIQUE,
    category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
    summary     TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entity_fields (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id  INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    field      TEXT NOT NULL,
    value      TEXT NOT NULL,
    chunk_id   INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fields_entity ON entity_fields(entity_id);
"""

_BROWSABLE_TABLES = (
    "documents", "chunks", "entities", "entity_fields", "categories", "meta",
)


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class KnowledgeDB:
    """Thread-safe wrapper around the single knowledge-base SQLite file.

    One connection is kept per thread (SQLite objects are not shared across
    threads); writes are serialized with a re-entrant lock.
    """

    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()
        self._write_lock = threading.RLock()
        self._version = 0
        self._init_schema()

    # ── connection ────────────────────────────────────────────────
    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            folder = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(folder, exist_ok=True)
            conn = sqlite3.connect(self.path, timeout=30)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.DatabaseError:
                pass
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            self._local.conn = conn
        return conn

    def _init_schema(self) -> None:
        with self._write_lock:
            conn = self._conn()
            conn.executescript(_SCHEMA)
            conn.commit()
            row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
                conn.commit()

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    # ── generic helpers ──────────────────────────────────────────
    @property
    def version(self) -> int:
        """Monotonic counter bumped on every write (used to invalidate caches)."""
        return self._version

    def query(self, sql: str, params: Iterable = ()) -> list[sqlite3.Row]:
        return self._conn().execute(sql, tuple(params)).fetchall()

    def query_one(self, sql: str, params: Iterable = ()) -> Optional[sqlite3.Row]:
        return self._conn().execute(sql, tuple(params)).fetchone()

    def write(self, sql: str, params: Iterable = ()) -> sqlite3.Cursor:
        with self._write_lock:
            conn = self._conn()
            cur = conn.execute(sql, tuple(params))
            conn.commit()
            self._version += 1
            return cur

    def write_many(self, sql: str, seq: Iterable) -> None:
        with self._write_lock:
            conn = self._conn()
            conn.executemany(sql, list(seq))
            conn.commit()
            self._version += 1

    # ── meta ─────────────────────────────────────────────────────
    def meta_get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self.query_one("SELECT value FROM meta WHERE key=?", (key,))
        return row["value"] if row else default

    def meta_set(self, key: str, value: str) -> None:
        self.write(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    # ── documents ────────────────────────────────────────────────
    def add_document(self, title: str, source_path: str, kind: str,
                     sha256: str, char_count: int) -> int:
        cur = self.write(
            "INSERT INTO documents(title, source_path, kind, sha256, added_at, char_count) "
            "VALUES(?,?,?,?,?,?)",
            (title, source_path, kind, sha256, _now(), char_count),
        )
        return int(cur.lastrowid)

    def document_by_hash(self, sha256: str) -> Optional[sqlite3.Row]:
        return self.query_one("SELECT * FROM documents WHERE sha256=?", (sha256,))

    def list_documents(self) -> list[sqlite3.Row]:
        return self.query(
            "SELECT d.*, (SELECT COUNT(*) FROM chunks WHERE doc_id=d.id) AS chunk_count "
            "FROM documents d ORDER BY d.id DESC"
        )

    def delete_document(self, doc_id: int) -> None:
        # Delete chunks first so the FTS delete trigger fires.
        self.write("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
        self.write("DELETE FROM documents WHERE id=?", (doc_id,))

    # ── chunks ───────────────────────────────────────────────────
    def add_chunks(self, doc_id: int, items: list[tuple[int, str, Optional[bytes]]]) -> None:
        self.write_many(
            "INSERT INTO chunks(doc_id, seq, text, embedding) VALUES(?,?,?,?)",
            [(doc_id, seq, text, emb) for seq, text, emb in items],
        )

    def count_chunks(self, doc_id: Optional[int] = None) -> int:
        if doc_id is None:
            row = self.query_one("SELECT COUNT(*) AS n FROM chunks")
        else:
            row = self.query_one("SELECT COUNT(*) AS n FROM chunks WHERE doc_id=?", (doc_id,))
        return int(row["n"]) if row else 0

    def all_embeddings(self) -> list[sqlite3.Row]:
        return self.query(
            "SELECT id, embedding FROM chunks WHERE embedding IS NOT NULL ORDER BY id"
        )

    def chunks_without_embeddings(self) -> list[sqlite3.Row]:
        return self.query("SELECT id, text FROM chunks WHERE embedding IS NULL ORDER BY id")

    def chunks_by_ids(self, ids: list[int]) -> list[sqlite3.Row]:
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        return self.query(
            "SELECT c.id, c.text, c.doc_id, d.title "
            "FROM chunks c LEFT JOIN documents d ON d.id = c.doc_id "
            f"WHERE c.id IN ({marks})",
            ids,
        )

    def search_fts(self, match: str, limit: int = 20) -> list[sqlite3.Row]:
        return self.query(
            "SELECT c.id, c.text, c.doc_id, d.title, bm25(chunks_fts) AS rank "
            "FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid "
            "LEFT JOIN documents d ON d.id = c.doc_id "
            "WHERE chunks_fts MATCH ? ORDER BY rank LIMIT ?",
            (match, limit),
        )

    # ── categories ──────────────────────────────────────────────
    def list_categories(self) -> list[dict]:
        rows = self.query("SELECT * FROM categories ORDER BY name")
        out = []
        for r in rows:
            try:
                fields = json.loads(r["fields_json"])
            except (ValueError, TypeError):
                fields = []
            out.append({"id": r["id"], "name": r["name"], "fields": fields})
        return out

    def category_by_name(self, name: str) -> Optional[sqlite3.Row]:
        return self.query_one("SELECT * FROM categories WHERE name=?", (name,))

    def upsert_category(self, name: str, fields: list[dict]) -> int:
        payload = json.dumps(fields, ensure_ascii=False)
        existing = self.category_by_name(name)
        if existing:
            self.write("UPDATE categories SET fields_json=? WHERE id=?", (payload, existing["id"]))
            return int(existing["id"])
        cur = self.write("INSERT INTO categories(name, fields_json) VALUES(?,?)", (name, payload))
        return int(cur.lastrowid)

    def delete_category(self, category_id: int) -> None:
        self.write("DELETE FROM categories WHERE id=?", (category_id,))

    # ── entities ─────────────────────────────────────────────────
    def entity_by_norm(self, norm_name: str) -> Optional[sqlite3.Row]:
        return self.query_one(
            "SELECT e.*, c.name AS category FROM entities e "
            "LEFT JOIN categories c ON c.id = e.category_id "
            "WHERE e.norm_name=?",
            (norm_name,),
        )

    def entity_names(self) -> list[sqlite3.Row]:
        return self.query("SELECT id, name, norm_name FROM entities ORDER BY name")

    def upsert_entity(self, name: str, norm_name: str, category_id: Optional[int],
                      summary: str) -> tuple[int, bool]:
        existing = self.entity_by_norm(norm_name)
        if existing:
            return int(existing["id"]), False
        cur = self.write(
            "INSERT INTO entities(name, norm_name, category_id, summary, created_at) "
            "VALUES(?,?,?,?,?)",
            (name, norm_name, category_id, summary, _now()),
        )
        return int(cur.lastrowid), True

    def update_entity(self, entity_id: int, name: Optional[str] = None,
                     category_id: Optional[int] = None,
                     summary: Optional[str] = None) -> None:
        sets, params = [], []
        if name is not None:
            sets.append("name=?")
            params.append(name)
        if category_id is not None:
            sets.append("category_id=?")
            params.append(category_id)
        if summary is not None:
            sets.append("summary=?")
            params.append(summary)
        if not sets:
            return
        params.append(entity_id)
        self.write(f"UPDATE entities SET {', '.join(sets)} WHERE id=?", params)

    def delete_entity(self, entity_id: int) -> None:
        self.write("DELETE FROM entities WHERE id=?", (entity_id,))

    def list_entities(self) -> list[sqlite3.Row]:
        return self.query(
            "SELECT e.*, c.name AS category, "
            "(SELECT COUNT(*) FROM entity_fields WHERE entity_id=e.id) AS field_count "
            "FROM entities e LEFT JOIN categories c ON c.id = e.category_id "
            "ORDER BY c.name, e.name"
        )

    def add_entity_field(self, entity_id: int, field: str, value: str,
                         chunk_id: Optional[int] = None) -> None:
        self.write(
            "INSERT INTO entity_fields(entity_id, field, value, chunk_id, created_at) "
            "VALUES(?,?,?,?,?)",
            (entity_id, field, value, chunk_id, _now()),
        )

    def set_entity_field(self, entity_id: int, field: str, value: str,
                         chunk_id: Optional[int] = None) -> None:
        """Keep one row per field: update when present, insert otherwise."""
        row = self.query_one(
            "SELECT id FROM entity_fields WHERE entity_id=? AND field=? "
            "ORDER BY id DESC LIMIT 1",
            (entity_id, field),
        )
        if row:
            self.write("UPDATE entity_fields SET value=?, chunk_id=? WHERE id=?",
                       (value, chunk_id, row["id"]))
        else:
            self.add_entity_field(entity_id, field, value, chunk_id)

    def entity_fields(self, entity_id: int) -> list[sqlite3.Row]:
        return self.query(
            "SELECT * FROM entity_fields WHERE entity_id=? ORDER BY id", (entity_id,)
        )

    def delete_entity_field(self, field_id: int) -> None:
        self.write("DELETE FROM entity_fields WHERE id=?", (field_id,))

    def entity_sources(self, entity_id: int, limit: int = 5) -> list[sqlite3.Row]:
        return self.query(
            "SELECT DISTINCT c.id, c.text, d.title FROM entity_fields f "
            "JOIN chunks c ON c.id = f.chunk_id "
            "LEFT JOIN documents d ON d.id = c.doc_id "
            "WHERE f.entity_id=? LIMIT ?",
            (entity_id, limit),
        )

    # ── inspection (UI "Database" tab) ──────────────────────────
    def stats(self) -> dict:
        out = {}
        for table in _BROWSABLE_TABLES:
            row = self.query_one(f"SELECT COUNT(*) AS n FROM {table}")  # noqa: S608 - fixed names
            out[table] = int(row["n"]) if row else 0
        try:
            out["file_size"] = os.path.getsize(self.path)
        except OSError:
            out["file_size"] = 0
        return out

    def table_rows(self, table: str, limit: int = 500) -> list[sqlite3.Row]:
        if table not in _BROWSABLE_TABLES:
            raise ValueError(f"Unknown table: {table}")
        return self.query(f"SELECT * FROM {table} LIMIT ?", (limit,))  # noqa: S608 - whitelisted
