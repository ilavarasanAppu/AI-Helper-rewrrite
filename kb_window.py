"""Knowledge Base UI: manager window + entity details popup.

Uses the same dark palette as the rest of Win AI Helper. Every AI-heavy
operation runs in a background thread so the window never freezes.
"""
from __future__ import annotations

import os
import subprocess
from typing import Callable, Optional

from PySide6.QtCore import QPoint, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QCursor, QGuiApplication, QKeyEvent, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout,
    QHeaderView, QInputDialog, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMessageBox, QProgressBar, QPushButton, QScrollArea,
    QSplitter, QTabWidget, QTableWidget, QTableWidgetItem, QTextEdit,
    QVBoxLayout, QWidget,
)

from kb import KnowledgeBase

# ── palette (matches gui_overlay) ─────────────────────────────────
STYLE = """
QDialog { background: #15151a; }
QLabel { color: #d6d6de; background: transparent; border: none; }
QLabel#dim { color: #8f8f9c; }
QLabel#title { color: #ffffff; font-weight: bold; font-size: 15px; }
QTabWidget::pane { border: 1px solid #2a2a33; border-radius: 8px; top: -1px; }
QTabBar::tab { background: #1e1e24; color: #b8b8c2; padding: 7px 16px;
    border: 1px solid #2a2a33; border-bottom: none;
    border-top-left-radius: 6px; border-top-right-radius: 6px; margin-right: 4px; }
QTabBar::tab:selected { background: #2a2a44; color: #ffffff; border-color: #4338ca; }
QPushButton { background: #2a2a33; color: #e6e6e6; border: 1px solid #3a3a46;
    border-radius: 6px; padding: 5px 12px; }
QPushButton:hover { background: #3f3f4e; }
QPushButton:disabled { color: #6a6a75; background: #22222a; }
QLineEdit, QTextEdit { background: #141418; color: #e6e6e6;
    border: 1px solid #2f2f3a; border-radius: 6px; padding: 4px; }
QListWidget, QTableWidget { background: #141418; color: #e6e6e6;
    border: 1px solid #2f2f3a; border-radius: 6px;
    alternate-background-color: #191920; gridline-color: #262630; }
QHeaderView::section { background: #22222a; color: #b8b8c2; border: none; padding: 5px; }
QComboBox { background: #2a2a33; color: #e6e6e6; border: 1px solid #3a3a46;
    border-radius: 6px; padding: 4px 8px; }
QProgressBar { background: #141418; border: 1px solid #2f2f3a; border-radius: 5px;
    text-align: center; color: #e6e6e6; height: 14px; }
QProgressBar::chunk { background: #4338ca; border-radius: 4px; }
"""

POPUP_STYLE = """
QFrame#card { background: #1a1a2e; border: 1px solid #4338ca; border-radius: 10px; }
QLabel { color: #e6e6e6; background: transparent; border: none; }
QLabel#name { color: #ffffff; font-weight: bold; font-size: 14px; }
QLabel#badge { color: #c7c2ff; background: #2a2a44; border-radius: 8px;
    padding: 2px 8px; font-size: 11px; }
QLabel#dim { color: #8f8f9c; font-size: 11px; }
QLabel#field { color: #a9a4ff; font-weight: bold; }
QPushButton { background: #2a2a44; color: #e6e6e6; border: 1px solid #4338ca;
    border-radius: 6px; padding: 3px 10px; }
QPushButton:hover { background: #3a3a5e; }
QScrollBar:vertical { background: #1a1a2e; width: 8px; margin: 0; }
QScrollBar::handle:vertical { background: #3a3a5e; border-radius: 4px; min-height: 24px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
"""


# ── background worker ────────────────────────────────────────────
class KBWorker(QThread):
    """Runs a long knowledge-base job off the UI thread."""

    progress = Signal(str, float)
    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(self, fn: Callable, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self):
        try:
            result = self._fn(lambda msg, frac: self.progress.emit(msg, float(frac)))
            self.finished_ok.emit(result)
        except Exception as exc:  # noqa: BLE001 - surfaced in the UI
            self.failed.emit(f"{type(exc).__name__}: {exc}")


# ── details popup ────────────────────────────────────────────────
class EntityDetailsPopup(QWidget):
    """Small frameless popup near the cursor with the entity's full details."""

    AUTO_HIDE_MS = 30_000

    def __init__(self, kb: KnowledgeBase, kb_window: Optional["KnowledgeBaseWindow"] = None):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.kb = kb
        self.kb_window = kb_window
        self._details: Optional[dict] = None
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)
        self._build()

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
            "QScrollArea > QWidget > QWidget { background: transparent; }"
        )
        outer.addWidget(self.scroll)
        card = QFrame()
        card.setObjectName("card")
        self.scroll.setWidget(card)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)

        header = QHBoxLayout()
        self.name_label = QLabel("")
        self.name_label.setObjectName("name")
        self.cat_label = QLabel("")
        self.cat_label.setObjectName("badge")
        close_btn = QPushButton("✕")
        close_btn.setFixedWidth(30)
        close_btn.clicked.connect(self.hide)
        header.addWidget(self.name_label)
        header.addWidget(self.cat_label)
        header.addStretch(1)
        header.addWidget(close_btn)
        lay.addLayout(header)

        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        lay.addWidget(self.summary_label)

        self.fields_widget = QWidget()
        self.fields_layout = QVBoxLayout(self.fields_widget)
        self.fields_layout.setContentsMargins(0, 0, 0, 0)
        self.fields_layout.setSpacing(4)
        lay.addWidget(self.fields_widget)

        self.sources_label = QLabel("")
        self.sources_label.setObjectName("dim")
        self.sources_label.setWordWrap(True)
        lay.addWidget(self.sources_label)

        buttons = QHBoxLayout()
        copy_btn = QPushButton("📋 Copy")
        copy_btn.clicked.connect(self._copy)
        open_btn = QPushButton("📖 Open KB")
        open_btn.clicked.connect(self._open_kb)
        buttons.addStretch(1)
        buttons.addWidget(copy_btn)
        buttons.addWidget(open_btn)
        lay.addLayout(buttons)

        self.setStyleSheet(POPUP_STYLE)
        self.setFixedWidth(420)

    def _fit(self):
        self.adjustSize()
        self.resize(420, min(self.sizeHint().height(), 460))

    # ── public API ─────────────────────────────────────────────
    def try_show(self, text: str, x: Optional[int] = None,
                 y: Optional[int] = None) -> bool:
        """Show details for the selection. Returns False if nothing matched."""
        text = (text or "").strip()
        if not text or len(text) > 80:
            self.hide()
            return False
        try:
            details = self.kb.resolve(text)
        except Exception:
            details = None
        if not details:
            self.hide()
            return False
        self._details = details
        self._fill(details)
        self._fit()
        self._place(x, y)
        self.show()
        self.raise_()
        self._hide_timer.start(self.AUTO_HIDE_MS)
        return True

    # ── internals ─────────────────────────────────────────────
    def _clear_fields(self):
        while self.fields_layout.count():
            item = self.fields_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _fill(self, details: dict):
        self.name_label.setText(details.get("name", ""))
        self.cat_label.setText(details.get("category", ""))
        summary = details.get("summary") or ""
        self.summary_label.setText(summary)
        self.summary_label.setVisible(bool(summary))

        self._clear_fields()
        for entry in details.get("fields", []):
            row = QWidget()
            row_lay = QHBoxLayout(row)
            row_lay.setContentsMargins(0, 0, 0, 0)
            key = QLabel(f"{entry['field']}:")
            key.setObjectName("field")
            key.setMinimumWidth(90)
            key.setAlignment(Qt.AlignTop | Qt.AlignLeft)
            value = QLabel(entry["value"])
            value.setWordWrap(True)
            row_lay.addWidget(key)
            row_lay.addWidget(value, 1)
            self.fields_layout.addWidget(row)

        sources = details.get("sources", [])
        if sources:
            src = sources[0]
            snippet = src["snippet"].replace("\n", " ")
            if len(snippet) > 120:
                snippet = snippet[:117] + "…"
            extra = f" (+{len(sources) - 1} more)" if len(sources) > 1 else ""
            self.sources_label.setText(f"📄 {src['title']}{extra}: {snippet}")
            self.sources_label.setVisible(True)
        else:
            self.sources_label.setVisible(False)

        self.adjustSize()

    def _place(self, x: Optional[int], y: Optional[int]):
        pos = QCursor.pos() if (x is None or y is None or (x == 0 and y == 0)) else QPoint(x, y)
        screen = QGuiApplication.screenAt(pos) or QApplication.primaryScreen()
        geo = screen.availableGeometry()
        w = self.width() or 420
        h = self.height() or 200
        px = min(pos.x() + 15, geo.right() - w - 10)
        py = min(pos.y() + 15, geo.bottom() - h - 10)
        self.move(max(geo.left() + 10, px), max(geo.top() + 10, py))

    def _copy(self):
        if not self._details:
            return
        d = self._details
        lines = [d.get("name", ""), f"Category: {d.get('category', '')}"]
        if d.get("summary"):
            lines.append(d["summary"])
        for entry in d.get("fields", []):
            lines.append(f"{entry['field']}: {entry['value']}")
        QApplication.clipboard().setText("\n".join(lines))

    def _open_kb(self):
        if self.kb_window is not None and self._details:
            self.kb_window.open_for_entity(self._details.get("id"))
        self.hide()

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() == Qt.Key_Escape:
            self.hide()
            return
        super().keyPressEvent(event)


# ── manager window ──────────────────────────────────────────────
class KnowledgeBaseWindow(QDialog):
    """Full knowledge-base manager: documents, entities, search, database."""

    def __init__(self, kb: KnowledgeBase, ollama_service=None, parent=None):
        super().__init__(parent)
        self.kb = kb
        self.ollama = ollama_service
        self._worker: Optional[KBWorker] = None
        self._ask_worker = None
        self.setWindowTitle("📚 Knowledge Base")
        self.resize(1000, 700)
        self.setStyleSheet(STYLE)
        self._build()

    # ── construction ─────────────────────────────────────────
    def _build(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_documents_tab(), "📄 Documents")
        self.tabs.addTab(self._build_entities_tab(), "🏷 Entities")
        self.tabs.addTab(self._build_search_tab(), "🔎 Search")
        self.tabs.addTab(self._build_database_tab(), "🗄 Database")
        lay.addWidget(self.tabs)
        self.refresh_all()

    # ── documents tab ────────────────────────────────────────
    def _build_documents_tab(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)

        bar = QHBoxLayout()
        self.btn_add_files = QPushButton("➕ Add File / Document")
        self.btn_add_files.setToolTip("Select one or more PDF, DOCX, TXT, MD, JSON, CSV files")
        self.btn_add_files.clicked.connect(self._add_files)
        self.btn_add_folder = QPushButton("📁 Add Folder")
        self.btn_add_folder.setToolTip("Recursively import all supported documents from a folder")
        self.btn_add_folder.clicked.connect(self._add_folder)
        self.btn_add_text = QPushButton("📝 Add Text")
        self.btn_add_text.setToolTip("Paste raw text directly into the RAG knowledge base")
        self.btn_add_text.clicked.connect(self._add_text)
        self.btn_reextract = QPushButton("⟳ Re-extract Entities")
        self.btn_reextract.clicked.connect(self._reextract_all)
        self.btn_delete_doc = QPushButton("🗑 Delete Selected")
        self.btn_delete_doc.clicked.connect(self._delete_document)
        for btn in (self.btn_add_files, self.btn_add_folder, self.btn_add_text,
                    self.btn_reextract, self.btn_delete_doc):
            bar.addWidget(btn)
        bar.addStretch(1)
        lay.addLayout(bar)

        self.doc_table = QTableWidget(0, 6)
        self.doc_table.setHorizontalHeaderLabels(
            ["ID", "Title", "Type", "Chars", "Chunks", "Added"]
        )
        self.doc_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.doc_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.doc_table.setAlternatingRowColors(True)
        self.doc_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        lay.addWidget(self.doc_table, 1)

        self.doc_progress = QProgressBar()
        self.doc_progress.setRange(0, 100)
        self.doc_progress.setVisible(False)
        self.doc_status = QLabel("")
        self.doc_status.setObjectName("dim")
        lay.addWidget(self.doc_progress)
        lay.addWidget(self.doc_status)
        return page

    # ── entities tab ────────────────────────────────────────
    def _build_entities_tab(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        splitter = QSplitter(Qt.Horizontal)

        # categories (left)
        left = QWidget()
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.addWidget(QLabel("Categories & fields"))
        self.cat_list = QListWidget()
        self.cat_list.currentRowChanged.connect(self._on_category_selected)
        left_lay.addWidget(self.cat_list, 1)
        cat_btns = QHBoxLayout()
        self.btn_add_cat = QPushButton("➕")
        self.btn_add_cat.setToolTip("Add category")
        self.btn_add_cat.clicked.connect(self._add_category)
        self.btn_save_cat = QPushButton("💾 Save")
        self.btn_save_cat.setToolTip("Save category fields")
        self.btn_save_cat.clicked.connect(self._save_category)
        self.btn_del_cat = QPushButton("🗑")
        self.btn_del_cat.setToolTip("Delete category")
        self.btn_del_cat.clicked.connect(self._delete_category)
        cat_btns.addWidget(self.btn_add_cat)
        cat_btns.addWidget(self.btn_save_cat)
        cat_btns.addWidget(self.btn_del_cat)
        left_lay.addLayout(cat_btns)
        self.field_table = QTableWidget(0, 2)
        self.field_table.setHorizontalHeaderLabels(["Field", "Description"])
        self.field_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        left_lay.addWidget(self.field_table, 1)
        field_btns = QHBoxLayout()
        add_field = QPushButton("➕ Field")
        add_field.clicked.connect(lambda: self.field_table.insertRow(self.field_table.rowCount()))
        del_field = QPushButton("🗑 Field")
        del_field.clicked.connect(self._delete_field_row)
        field_btns.addWidget(add_field)
        field_btns.addWidget(del_field)
        left_lay.addLayout(field_btns)
        splitter.addWidget(left)

        # entities (right)
        right = QWidget()
        right_lay = QVBoxLayout(right)
        right_lay.setContentsMargins(0, 0, 0, 0)
        right_lay.addWidget(QLabel("Entities"))
        self.entity_table = QTableWidget(0, 5)
        self.entity_table.setHorizontalHeaderLabels(
            ["ID", "Name", "Category", "Fields", "Summary"]
        )
        self.entity_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.entity_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.entity_table.setAlternatingRowColors(True)
        self.entity_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
        self.entity_table.itemSelectionChanged.connect(self._on_entity_selected)
        right_lay.addWidget(self.entity_table, 1)

        edit_row = QHBoxLayout()
        self.entity_name_edit = QLineEdit()
        self.entity_name_edit.setPlaceholderText("Entity name")
        self.entity_cat_combo = QComboBox()
        edit_row.addWidget(QLabel("Name:"))
        edit_row.addWidget(self.entity_name_edit, 1)
        edit_row.addWidget(QLabel("Category:"))
        edit_row.addWidget(self.entity_cat_combo)
        right_lay.addLayout(edit_row)

        self.entity_fields_table = QTableWidget(0, 2)
        self.entity_fields_table.setHorizontalHeaderLabels(["Field", "Value"])
        self.entity_fields_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        right_lay.addWidget(self.entity_fields_table, 1)

        self.entity_summary = QTextEdit()
        self.entity_summary.setPlaceholderText("Summary")
        self.entity_summary.setFixedHeight(64)
        right_lay.addWidget(self.entity_summary)

        ent_btns = QHBoxLayout()
        add_ent_field = QPushButton("➕ Field")
        add_ent_field.clicked.connect(
            lambda: self.entity_fields_table.insertRow(self.entity_fields_table.rowCount()))
        self.btn_save_entity = QPushButton("💾 Save Entity")
        self.btn_save_entity.clicked.connect(self._save_entity)
        self.btn_del_entity = QPushButton("🗑 Delete Entity")
        self.btn_del_entity.clicked.connect(self._delete_entity)
        ent_btns.addWidget(add_ent_field)
        ent_btns.addStretch(1)
        ent_btns.addWidget(self.btn_save_entity)
        ent_btns.addWidget(self.btn_del_entity)
        right_lay.addLayout(ent_btns)
        splitter.addWidget(right)
        splitter.setSizes([380, 600])
        lay.addWidget(splitter)
        return page

    # ── search tab ──────────────────────────────────────────
    def _build_search_tab(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        row = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Search the knowledge base…")
        self.search_input.returnPressed.connect(self._search)
        self.btn_search = QPushButton("🔍 Search")
        self.btn_search.clicked.connect(self._search)
        self.btn_ask = QPushButton("🤖 Ask KB")
        self.btn_ask.clicked.connect(self._ask_kb)
        row.addWidget(self.search_input, 1)
        row.addWidget(self.btn_search)
        row.addWidget(self.btn_ask)
        lay.addLayout(row)

        self.search_results = QListWidget()
        self.search_results.itemDoubleClicked.connect(self._show_result_text)
        lay.addWidget(self.search_results, 1)

        self.answer_view = QTextEdit()
        self.answer_view.setReadOnly(True)
        self.answer_view.setPlaceholderText("Answer from the RAG system appears here…")
        self.answer_view.setMinimumHeight(160)
        lay.addWidget(self.answer_view, 1)
        return page

    # ── database tab ────────────────────────────────────────
    def _build_database_tab(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        self.db_stats_label = QLabel("")
        lay.addWidget(self.db_stats_label)

        row = QHBoxLayout()
        row.addWidget(QLabel("Table:"))
        self.db_table_combo = QComboBox()
        self.db_table_combo.addItems(
            ["documents", "chunks", "entities", "entity_fields", "categories", "meta"]
        )
        self.db_table_combo.currentTextChanged.connect(lambda _t: self._load_db_table())
        btn_refresh = QPushButton("🔄 Refresh")
        btn_refresh.clicked.connect(self.refresh_database_tab)
        btn_open = QPushButton("📂 Open DB Folder")
        btn_open.clicked.connect(self._open_db_folder)
        row.addWidget(self.db_table_combo)
        row.addWidget(btn_refresh)
        row.addStretch(1)
        row.addWidget(btn_open)
        lay.addLayout(row)

        self.db_table = QTableWidget(0, 0)
        self.db_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.db_table.setAlternatingRowColors(True)
        lay.addWidget(self.db_table, 1)
        return page

    # ── refresh helpers ─────────────────────────────────────
    def refresh_all(self):
        try:
            self._refresh_documents()
            self._refresh_categories()
            self._refresh_entities()
            self.refresh_database_tab()
        except Exception as exc:  # noqa: BLE001
            print(f"[KnowledgeBaseWindow] refresh error: {exc}")

    def _refresh_documents(self):
        docs = self.kb.db.list_documents()
        self.doc_table.setRowCount(len(docs))
        for row, doc in enumerate(docs):
            values = [doc["id"], doc["title"], doc["kind"], doc["char_count"],
                      doc["chunk_count"], doc["added_at"]]
            for col, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                if col == 0:
                    item.setData(Qt.UserRole, int(doc["id"]))
                self.doc_table.setItem(row, col, item)

    def _refresh_categories(self):
        current = self.cat_list.currentRow()
        self.cat_list.blockSignals(True)
        self.cat_list.clear()
        for cat in self.kb.list_categories():
            item = QListWidgetItem(cat["name"])
            item.setData(Qt.UserRole, cat["id"])
            self.cat_list.addItem(item)
        self.cat_list.blockSignals(False)
        if 0 <= current < self.cat_list.count():
            self.cat_list.setCurrentRow(current)
        self.entity_cat_combo.clear()
        for cat in self.kb.list_categories():
            self.entity_cat_combo.addItem(cat["name"], cat["id"])

    def _refresh_entities(self):
        entities = self.kb.db.list_entities()
        self.entity_table.setRowCount(len(entities))
        for row, ent in enumerate(entities):
            values = [ent["id"], ent["name"], ent["category"] or "",
                      ent["field_count"], (ent["summary"] or "")[:120]]
            for col, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                if col == 0:
                    item.setData(Qt.UserRole, int(ent["id"]))
                self.entity_table.setItem(row, col, item)

    def refresh_database_tab(self):
        stats = self.kb.stats()
        size_kb = stats.get("file_size", 0) / 1024
        self.db_stats_label.setText(
            f"DB: {self.kb.db_path}   ({size_kb:.1f} KB)   "
            f"documents: {stats['documents']} · chunks: {stats['chunks']} · "
            f"entities: {stats['entities']} · fields: {stats['entity_fields']} · "
            f"categories: {stats['categories']}"
        )
        self._load_db_table()

    def _load_db_table(self):
        table = self.db_table_combo.currentText()
        try:
            rows = self.kb.db.table_rows(table)
        except Exception:
            rows = []
        self.db_table.clear()
        if not rows:
            self.db_table.setRowCount(0)
            self.db_table.setColumnCount(0)
            return
        headers = list(rows[0].keys())
        self.db_table.setColumnCount(len(headers))
        self.db_table.setHorizontalHeaderLabels(headers)
        self.db_table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, header in enumerate(headers):
                value = row[header]
                if isinstance(value, bytes):
                    value = f"<{len(value)} bytes>"
                self.db_table.setItem(r, c, QTableWidgetItem(str(value)))
        self.db_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)

    # ── documents actions ──────────────────────────────────
    def _set_busy(self, busy: bool, message: str = ""):
        for btn in (self.btn_add_files, self.btn_add_text, self.btn_reextract,
                    self.btn_delete_doc):
            btn.setEnabled(not busy)
        self.doc_progress.setVisible(busy)
        if message:
            self.doc_status.setText(message)
        if not busy:
            self.doc_progress.setValue(100)

    def _start_worker(self, fn: Callable, on_done: Callable):
        if self._worker is not None and self._worker.isRunning():
            QMessageBox.information(self, "Knowledge Base", "A job is already running.")
            return
        self._set_busy(True, "Working…")
        self.doc_progress.setValue(0)
        self._worker = KBWorker(fn, self)
        self._worker.progress.connect(self._on_progress)
        self._worker.failed.connect(self._on_worker_failed)
        self._worker.finished_ok.connect(on_done)
        self._worker.start()

    def _on_progress(self, message: str, frac: float):
        self.doc_status.setText(message)
        self.doc_progress.setValue(int(max(0.0, min(1.0, frac)) * 100))

    def _on_worker_failed(self, message: str):
        self._set_busy(False, f"✗ {message}")
        self.refresh_all()

    def _ingest_paths(self, paths: list[str]):
        if not paths:
            return
        extract = True
        if not self.kb.extractor.available:
            extract = False
            QMessageBox.information(
                self, "Knowledge Base",
                "No AI model is available right now, so entities will not be "
                "extracted automatically. You can run 'Re-extract Entities' later.",
            )

        def job(progress):
            results = []
            for i, path in enumerate(paths):
                def sub_progress(msg, frac, _i=i):
                    progress(f"[{_i + 1}/{len(paths)}] {msg}", (_i + frac) / len(paths))
                try:
                    results.append(self.kb.add_file(path, progress=sub_progress, extract=extract))
                except Exception as exc:
                    results.append({"skipped": True, "error": str(exc), "path": path})
            return results

        def done(results):
            self._set_busy(False, "✓ Finished")
            self.refresh_all()
            added = [r for r in results if not r.get("skipped")]
            skipped = [r for r in results if r.get("skipped")]
            msg = f"✓ Added {len(added)} document(s)."
            if skipped:
                msg += f" Skipped {len(skipped)} (duplicate, empty, or error)."
            self.doc_status.setText(msg)

        self._start_worker(job, done)

    def _add_files(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Add documents", "",
            "Documents (*.pdf *.docx *.txt *.md *.markdown *.json *.csv *.log *.rst *.tsv *.xml *.yaml *.yml)",
        )
        self._ingest_paths(paths)

    def _add_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Select folder to index into RAG Knowledge Base", "")
        if not folder:
            return
        from kb.ingest import SUPPORTED_EXTS
        paths: list[str] = []
        for root, _dirs, files in os.walk(folder):
            for fname in files:
                ext = os.path.splitext(fname)[1].lower()
                if ext in SUPPORTED_EXTS:
                    paths.append(os.path.join(root, fname))
        if not paths:
            QMessageBox.information(
                self, "No Supported Documents",
                f"No supported files found in:\n{folder}\n\n"
                f"Supported: {', '.join(sorted(SUPPORTED_EXTS))}",
            )
            return
        self._ingest_paths(paths)

    def _add_text(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Add text")
        dialog.resize(520, 380)
        dialog.setStyleSheet(STYLE)
        lay = QVBoxLayout(dialog)
        title_edit = QLineEdit()
        title_edit.setPlaceholderText("Title")
        text_edit = QTextEdit()
        text_edit.setPlaceholderText("Paste the text here…")
        btn_row = QHBoxLayout()
        ok = QPushButton("Add")
        cancel = QPushButton("Cancel")
        ok.clicked.connect(dialog.accept)
        cancel.clicked.connect(dialog.reject)
        btn_row.addStretch(1)
        btn_row.addWidget(ok)
        btn_row.addWidget(cancel)
        lay.addWidget(title_edit)
        lay.addWidget(text_edit, 1)
        lay.addLayout(btn_row)
        if dialog.exec() != QDialog.Accepted:
            return
        title, text = title_edit.text().strip(), text_edit.toPlainText()
        if not text.strip():
            return

        def job(progress):
            return self.kb.add_text(title, text, progress=progress,
                                    extract=self.kb.extractor.available)

        def done(result):
            self._set_busy(False, "✓ Text added")
            self.refresh_all()

        self._start_worker(job, done)

    def _reextract_all(self):
        if not self.kb.extractor.available:
            QMessageBox.information(self, "Knowledge Base", "No AI model is available.")
            return
        def job(progress):
            return self.kb.reextract_document(None, progress=progress)

        def done(count):
            self._set_busy(False, f"✓ Re-extraction finished ({count} entity mentions)")
            self.refresh_all()

        self._start_worker(job, done)

    def _delete_document(self):
        row = self.doc_table.currentRow()
        if row < 0:
            return
        doc_id = self.doc_table.item(row, 0).data(Qt.UserRole)
        title = self.doc_table.item(row, 1).text()
        if QMessageBox.question(
            self, "Delete document",
            f"Delete '{title}' and all of its chunks?",
        ) != QMessageBox.Yes:
            return
        self.kb.delete_document(int(doc_id))
        self.refresh_all()

    # ── entities actions ───────────────────────────────────
    def _on_category_selected(self, row: int):
        self.field_table.setRowCount(0)
        if row < 0:
            return
        cat_id = self.cat_list.item(row).data(Qt.UserRole)
        for cat in self.kb.list_categories():
            if cat["id"] == cat_id:
                for field in cat["fields"]:
                    r = self.field_table.rowCount()
                    self.field_table.insertRow(r)
                    self.field_table.setItem(r, 0, QTableWidgetItem(field.get("name", "")))
                    self.field_table.setItem(r, 1, QTableWidgetItem(field.get("description", "")))
                break

    def _add_category(self):
        name, ok = QInputDialog.getText(self, "New category", "Category name (e.g. Person):")
        if not ok or not name.strip():
            return
        self.kb.save_category(name.strip(), [])
        self._refresh_categories()
        self.refresh_database_tab()

    def _save_category(self):
        row = self.cat_list.currentRow()
        if row < 0:
            return
        name = self.cat_list.item(row).text()
        fields = []
        for r in range(self.field_table.rowCount()):
            name_item = self.field_table.item(r, 0)
            desc_item = self.field_table.item(r, 1)
            field_name = name_item.text().strip() if name_item else ""
            if field_name:
                fields.append({"name": field_name,
                               "description": desc_item.text().strip() if desc_item else ""})
        self.kb.save_category(name, fields)
        self.doc_status.setText(f"✓ Category '{name}' saved")
        self._refresh_categories()
        self.refresh_database_tab()

    def _delete_category(self):
        row = self.cat_list.currentRow()
        if row < 0:
            return
        cat_id = self.cat_list.item(row).data(Qt.UserRole)
        name = self.cat_list.item(row).text()
        if QMessageBox.question(self, "Delete category", f"Delete category '{name}'?") != QMessageBox.Yes:
            return
        self.kb.delete_category(int(cat_id))
        self._refresh_categories()
        self._refresh_entities()
        self.refresh_database_tab()

    def _delete_field_row(self):
        row = self.field_table.currentRow()
        if row >= 0:
            self.field_table.removeRow(row)

    def _on_entity_selected(self):
        row = self.entity_table.currentRow()
        if row < 0:
            return
        entity_id = self.entity_table.item(row, 0).data(Qt.UserRole)
        entity = self.kb.db.query_one("SELECT * FROM entities WHERE id=?", (entity_id,))
        if entity is None:
            return
        self.entity_name_edit.setText(entity["name"])
        idx = self.entity_cat_combo.findData(entity["category_id"])
        self.entity_cat_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.entity_summary.setPlainText(entity["summary"] or "")
        fields = self.kb.db.entity_fields(int(entity_id))
        self.entity_fields_table.setRowCount(len(fields))
        for r, field in enumerate(fields):
            self.entity_fields_table.setItem(r, 0, QTableWidgetItem(field["field"]))
            self.entity_fields_table.setItem(r, 1, QTableWidgetItem(field["value"]))

    def _save_entity(self):
        row = self.entity_table.currentRow()
        if row < 0:
            return
        entity_id = int(self.entity_table.item(row, 0).data(Qt.UserRole))
        name = self.entity_name_edit.text().strip()
        if not name:
            return
        category_id = self.entity_cat_combo.currentData()
        self.kb.db.update_entity(entity_id, name=name, category_id=category_id,
                                summary=self.entity_summary.toPlainText().strip())
        # fields: replace the stored set with the table's content
        for existing in self.kb.db.entity_fields(entity_id):
            self.kb.db.delete_entity_field(int(existing["id"]))
        for r in range(self.entity_fields_table.rowCount()):
            key_item = self.entity_fields_table.item(r, 0)
            val_item = self.entity_fields_table.item(r, 1)
            key = key_item.text().strip() if key_item else ""
            value = val_item.text().strip() if val_item else ""
            if key and value:
                self.kb.db.add_entity_field(entity_id, key, value)
        self._refresh_entities()
        self.refresh_database_tab()
        self.doc_status.setText("✓ Entity saved")

    def _delete_entity(self):
        row = self.entity_table.currentRow()
        if row < 0:
            return
        entity_id = int(self.entity_table.item(row, 0).data(Qt.UserRole))
        name = self.entity_table.item(row, 1).text()
        if QMessageBox.question(self, "Delete entity", f"Delete entity '{name}'?") != QMessageBox.Yes:
            return
        self.kb.db.delete_entity(entity_id)
        self._refresh_entities()
        self.refresh_database_tab()

    # ── search actions ────────────────────────────────────
    def _search(self):
        query = self.search_input.text().strip()
        if not query:
            return
        self.search_results.clear()
        for hit in self.kb.search_chunks(query, top_k=15):
            snippet = hit["text"].replace("\n", " ")[:110]
            item = QListWidgetItem(f"{hit['title']} · {snippet}")
            item.setData(Qt.UserRole, hit["text"])
            self.search_results.addItem(item)
        if self.search_results.count() == 0:
            self.search_results.addItem("No matches.")

    def _show_result_text(self, item: QListWidgetItem):
        text = item.data(Qt.UserRole)
        if text:
            self.answer_view.setPlainText(text)

    def _ask_kb(self):
        query = self.search_input.text().strip()
        if not query:
            return
        if self._ask_worker is not None and self._ask_worker.isRunning():
            return
        from gui_overlay import WorkerThread  # reuse the existing streaming worker
        self.answer_view.setPlainText("")
        self.btn_ask.setEnabled(False)
        self._ask_worker = WorkerThread(lambda: self.kb.ask_stream(query))
        self._ask_worker.chunk_received.connect(self._append_answer)
        self._ask_worker.finished.connect(lambda: self.btn_ask.setEnabled(True))
        self._ask_worker.start()

    def _append_answer(self, chunk: str):
        self.answer_view.moveCursor(QTextCursor.End)
        self.answer_view.insertPlainText(chunk)

    # ── database actions ──────────────────────────────────
    def _open_db_folder(self):
        folder = os.path.dirname(os.path.abspath(self.kb.db_path))
        try:
            if os.name == "nt":
                subprocess.Popen(["explorer", folder])
            else:
                subprocess.Popen(["xdg-open", folder])
        except Exception:
            pass

    # ── public entry points ───────────────────────────────
    def open_window(self):
        self.refresh_all()
        self.show()
        self.raise_()
        self.activateWindow()

    def open_for_entity(self, entity_id: Optional[int]):
        self.open_window()
        self.tabs.setCurrentIndex(1)
        if entity_id is None:
            return
        for row in range(self.entity_table.rowCount()):
            item = self.entity_table.item(row, 0)
            if item and int(item.data(Qt.UserRole)) == int(entity_id):
                self.entity_table.selectRow(row)
                break
