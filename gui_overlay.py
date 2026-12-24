"""
=============================================================================
⚡ Win AI Helper — Graphical Overlay & UI Suite
=============================================================================
Provides:
  - AIHelperWindow: Spotlight-style Quick Bar window (Ctrl+Alt+G)
  - NearbySuggestionPopup: Floating pill/bar near cursor on text selection/copy
  - SettingsDialog: AI Provider, Model, Theme, and Connection Test settings
  - HistoryDialog & HistoryManager: Interaction history, search, and Markdown export
  - QuickHelpDialog: Shortcuts and smart action command reference
  - AddSkillDialog: Dynamic prompt directives and custom skill management
  - ThinkFilter: Strips model reasoning/thought tags cleanly in real time
=============================================================================
"""

import os
import re
import sys
import time
import json
import ctypes
import urllib.request
import urllib.error
import threading
from datetime import datetime
from typing import Optional, List, Tuple

from PySide6.QtCore import Qt, QThread, Signal, QTimer, QPoint, QUrl, QStringListModel, QMimeData
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QTextEdit, QPlainTextEdit, QLineEdit,
    QPushButton, QLabel, QFrame, QScrollArea, QApplication, QMessageBox,
    QComboBox, QCompleter, QDialog, QFormLayout, QMenu, QFileDialog, QSpinBox,
    QGroupBox, QListWidget, QListWidgetItem, QCheckBox, QTabWidget
)
from PySide6.QtGui import (
    QFont, QColor, QPalette, QClipboard, QPixmap, QPainter, QCursor,
    QAction, QMouseEvent, QGuiApplication
)

from skills import SkillManager
from ollama_service import OllamaService


# ── Windows API helper for restoring target window & pasting ──────────────
def paste_text_to_window(hwnd: Optional[int], text: str):
    """
    Restores foreground focus to the given window handle, copies text to the
    clipboard, and simulates Ctrl+V to paste the text directly into the target app.
    """
    if not text:
        return

    try:
        QApplication.clipboard().setText(text)
    except Exception:
        pass

    if hwnd:
        try:
            u32 = ctypes.windll.user32
            if u32.IsWindow(hwnd):
                if u32.IsIconic(hwnd):
                    u32.ShowWindow(hwnd, 9)  # SW_RESTORE
                u32.SetForegroundWindow(hwnd)
                if u32.GetForegroundWindow() != hwnd:
                    # Windows Alt-key toggle trick to bypass foreground lock restrictions
                    u32.keybd_event(0x12, 0, 0, 0)
                    u32.keybd_event(0x12, 0, 2, 0)
                    u32.SetForegroundWindow(hwnd)
        except Exception:
            pass

    def _simulate_paste():
        try:
            import pyautogui
            pyautogui.hotkey("ctrl", "v")
        except Exception:
            pass

    QTimer.singleShot(260, _simulate_paste)


# ── Text Cleaning & Thought Filter ─────────────────────────────────────────
class ThinkFilter:
    """
    Filters out <think>...</think>, <thought>...</thought>, and <reasoning>
    blocks in real time as chunks arrive from streaming reasoning models.
    """

    def __init__(self, on_thinking_state_change=None):
        self.buffer = ""
        self.in_think = False
        self.on_thinking_state_change = on_thinking_state_change

    def reset(self):
        self.buffer = ""
        self.in_think = False

    def process_chunk(self, chunk: str) -> str:
        self.buffer += chunk
        output = ""

        while self.buffer:
            if not self.in_think:
                # Look for opening tag
                match = re.search(r'<(think|thought|reasoning)>', self.buffer, re.IGNORECASE)
                if match:
                    start, end = match.span()
                    output += self.buffer[:start]
                    self.buffer = self.buffer[end:]
                    self.in_think = True
                    if self.on_thinking_state_change:
                        self.on_thinking_state_change(True)
                else:
                    # Guard against partial open tags at chunk boundary
                    partial = re.search(r'<[a-zA-Z]*$', self.buffer)
                    if partial:
                        prefix = partial.group(0).lower()
                        if any(t.startswith(prefix) for t in ("<think>", "<thought>", "<reasoning>")):
                            safe_len = partial.start()
                            output += self.buffer[:safe_len]
                            self.buffer = self.buffer[safe_len:]
                            break
                    output += self.buffer
                    self.buffer = ""
            else:
                # Look for closing tag
                match = re.search(r'</(think|thought|reasoning)>', self.buffer, re.IGNORECASE)
                if match:
                    start, end = match.span()
                    self.buffer = self.buffer[end:]
                    self.in_think = False
                    if self.on_thinking_state_change:
                        self.on_thinking_state_change(False)
                else:
                    # Guard against partial close tags
                    partial = re.search(r'</[a-zA-Z]*$', self.buffer)
                    if partial:
                        prefix = partial.group(0).lower()
                        if any(t.startswith(prefix) for t in ("</think>", "</thought>", "</reasoning>")):
                            self.buffer = self.buffer[partial.start():]
                            break
                    self.buffer = ""
                    break

        return output

    def flush(self) -> str:
        if not self.in_think and self.buffer:
            res = self.buffer
            self.buffer = ""
            return res
        self.buffer = ""
        return ""


def clean_think_text(text: str) -> str:
    """Removes thinking blocks, conversational preambles, and outro fluff."""
    if not text:
        return text

    # Remove closed thinking blocks
    cleaned = re.sub(r'<(think|thought|reasoning)>.*?</\1>', '', text, flags=re.DOTALL | re.IGNORECASE)
    # Remove unclosed thinking blocks
    cleaned = re.sub(r'<(think|thought|reasoning)>.*', '', cleaned, flags=re.DOTALL | re.IGNORECASE).strip()

    # Strip conversational intro patterns
    intro_patterns = [
        r'^(?:sure|okay|ok|certainly|of course)[!.,]?\s*',
        r'^(?:here is|here\'s|below is|as requested|i will|let me|i have|i\'ve)[^:\n]*:\s*',
        r'^(?:here is|here\'s) (?:the |your )?(?:revised|enhanced|feathered|polished|translated|summarized|explained|summary|result|text|output)[^:\n]*:\s*',
    ]
    for _ in range(3):
        prev = cleaned
        for pat in intro_patterns:
            cleaned = re.sub(pat, '', cleaned, flags=re.IGNORECASE).strip()
        if cleaned == prev:
            break

    # Strip conversational outro patterns
    outro_patterns = [
        r'\n*(?:hope this helps|let me know if you need|is there anything else|feel free to ask)[^\n]*$'
    ]
    for pat in outro_patterns:
        cleaned = re.sub(pat, '', cleaned, flags=re.IGNORECASE).strip()

    return cleaned


# ── Background Worker Thread ───────────────────────────────────────────────
class WorkerThread(QThread):
    """Executes a generator function on a background thread and emits streamed chunks."""
    chunk_received = Signal(str)
    finished = Signal()

    def __init__(self, generator_func):
        super().__init__()
        self.generator_func = generator_func
        self.cancelled = threading.Event()

    def cancel(self):
        self.cancelled.set()

    def run(self):
        try:
            for chunk in self.generator_func():
                if self.cancelled.is_set():
                    break
                self.chunk_received.emit(chunk)
        except Exception as e:
            self.chunk_received.emit(f"\n[Error: {str(e)}]")
        finally:
            self.finished.emit()


# ── History Manager ────────────────────────────────────────────────────────
class HistoryManager:
    """Manages AI interaction history, persistence, deduplication, and export."""

    def __init__(self, filepath: Optional[str] = None, max_items: int = 150):
        if filepath is None:
            filepath = os.path.join(os.path.dirname(__file__), "history.json")
        self.filepath = filepath
        self.max_items = max_items
        self.history: List[dict] = self.load_history()

    def load_history(self) -> List[dict]:
        """Load history from file, pruning dangling 'started' items."""
        if os.path.exists(self.filepath):
            try:
                with open(self.filepath, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        # Clean up dangling entries with no response
                        clean_data = [
                            item for item in data
                            if isinstance(item, dict) and (item.get("response") or item.get("status") != "started")
                        ]
                        return clean_data[:self.max_items]
            except Exception:
                pass
        return []

    def save_history(self):
        """Save history list to JSON."""
        try:
            with open(self.filepath, "w", encoding="utf-8") as f:
                json.dump(self.history[:self.max_items], f, indent=2, ensure_ascii=False)
        except Exception:
            pass

    def add_started_entry(self, action: str, prompt: str, model: str = "") -> str:
        """Create a placeholder entry when generation begins. Returns the unique entry ID."""
        if not prompt or not prompt.strip():
            return ""
        entry_id = str(int(time.time() * 1000))
        entry = {
            "id": entry_id,
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "action": action or "ask",
            "prompt": prompt.strip(),
            "response": "",
            "model": model or "",
            "status": "started"
        }
        self.history.insert(0, entry)
        if len(self.history) > self.max_items:
            self.history = self.history[:self.max_items]
        self.save_history()
        return entry_id

    def add_entry(self, action: str, prompt: str, response: str, model: str = "",
                  status: str = "success", entry_id: Optional[str] = None):
        """Add or update an entry with the finished AI response."""
        clean_p = prompt.strip() if prompt else ""
        clean_r = response.strip() if response else ""
        if not clean_p or not clean_r:
            return

        # Attempt updating an existing entry matching the entry_id
        updated = False
        if entry_id:
            for item in self.history:
                if item.get("id") == str(entry_id):
                    item["response"] = clean_r
                    item["status"] = status
                    item["model"] = model or item.get("model", "")
                    item["action"] = action or item.get("action", "ask")
                    updated = True
                    break

        # If not matched by ID, check if top item is a matching 'started' entry
        if not updated and self.history:
            top = self.history[0]
            if top.get("status") == "started" and top.get("prompt") == clean_p:
                top["response"] = clean_r
                top["status"] = status
                top["model"] = model or top.get("model", "")
                top["action"] = action or top.get("action", "ask")
                updated = True

        # Otherwise insert a fresh entry
        if not updated:
            new_id = str(int(time.time() * 1000))
            entry = {
                "id": new_id,
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "action": action or "ask",
                "prompt": clean_p,
                "response": clean_r,
                "model": model or "",
                "status": status
            }
            self.history.insert(0, entry)

        if len(self.history) > self.max_items:
            self.history = self.history[:self.max_items]
        self.save_history()

    def delete_entry(self, entry_id: str) -> bool:
        """Deletes an entry by ID. Prevents crashes when clicking the trash icon."""
        if not entry_id:
            return False
        orig_len = len(self.history)
        self.history = [h for h in self.history if h.get("id") != str(entry_id)]
        if len(self.history) != orig_len:
            self.save_history()
            return True
        return False

    def clear_history(self):
        """Wipes all saved history."""
        self.history = []
        self.save_history()

    def search(self, query: str = "", action_filter: str = "") -> List[dict]:
        """Search history filtered by query keyword and action type."""
        results = self.history
        if action_filter and action_filter.lower() not in ("all", "all actions", ""):
            act = action_filter.lower().strip()
            results = [h for h in results if act in h.get("action", "").lower()]

        if query and query.strip():
            q = query.strip().lower()
            results = [
                h for h in results
                if q in h.get("prompt", "").lower()
                or q in h.get("response", "").lower()
                or q in h.get("action", "").lower()
                or q in h.get("model", "").lower()
            ]
        return results

    def export_to_markdown(self, target_path: Optional[str] = None) -> str:
        """Export history entries to a clean Markdown file."""
        if target_path is None:
            target_path = os.path.join(os.path.dirname(__file__), "history_export.md")

        lines = [
            "# ⚡ Win AI Helper — Interaction History Export",
            f"*Generated on {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}*",
            f"*Total Logged Entries: {len(self.history)}*",
            "",
            "---",
            ""
        ]
        for idx, item in enumerate(self.history, start=1):
            act = item.get("action", "QUERY").upper()
            ts = item.get("timestamp", "")
            model = item.get("model", "default")
            prompt = item.get("prompt", "")
            resp = item.get("response", "")
            lines.append(f"## {idx}. [{act}] {ts} (Model: `{model}`)")
            lines.append("")
            lines.append("### 📝 User Prompt")
            lines.append(f"```\n{prompt}\n```")
            lines.append("")
            lines.append("### 🤖 AI Response")
            lines.append(resp)
            lines.append("")
            lines.append("---")
            lines.append("")

        with open(target_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        return target_path


# ── History-Aware Line Edit ────────────────────────────────────────────────
class HistoryLineEdit(QLineEdit):
    """Single-line prompt editor supporting Up/Down arrow command history navigation."""

    def __init__(self, history_manager=None, parent=None):
        super().__init__(parent)
        self.history_manager = history_manager
        self.history_items: List[str] = []
        self.history_index = -1
        self.draft_text = ""

    def set_history_manager(self, history_manager):
        self.history_manager = history_manager

    def update_history_cache(self):
        if self.history_manager and hasattr(self.history_manager, "history"):
            raw = [h.get("prompt", "") for h in self.history_manager.history if h.get("prompt")]
            seen = set()
            self.history_items = []
            for p in raw:
                clean_p = p.strip()
                if clean_p and clean_p not in seen:
                    seen.add(clean_p)
                    self.history_items.append(clean_p)
        else:
            self.history_items = []
        self.history_index = -1

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Up:
            if self.history_index == -1:
                self.update_history_cache()
                self.draft_text = self.text()
            if self.history_items:
                if self.history_index < len(self.history_items) - 1:
                    self.history_index += 1
                    self.setText(self.history_items[self.history_index])
            return

        elif event.key() == Qt.Key_Down:
            if self.history_index >= 0:
                self.history_index -= 1
                if self.history_index == -1:
                    self.setText(self.draft_text)
                else:
                    self.setText(self.history_items[self.history_index])
            return

        super().keyPressEvent(event)


# ── Settings Dialog ────────────────────────────────────────────────────────
# ---------------------------------------------------------------------------
# SettingsDialog: AI Provider, Model, Theme, and Connection Test settings
# ---------------------------------------------------------------------------
class SettingsDialog(QDialog):
    """Configuration dialog for AI providers, models, endpoints, and themes."""

    PROVIDER_TYPES = ["ollama", "openai-compatible", "google"]

    def __init__(self, config: dict, parent=None):
        super().__init__(parent)
        self.config = config
        self.setWindowTitle("⚙️ AI Helper Settings")
        self.resize(700, 560)
        self._drag_active = False
        self._drag_start_pos = None
        self._editing_provider = None  # name of provider currently being edited

        self.setStyleSheet("""
            QDialog { background-color: #1e1e24; color: #e4e4e7; font-family: 'Segoe UI', sans-serif; }
            QLabel { color: #a1a1aa; font-size: 11px; font-weight: bold; }
            QGroupBox { color: #818cf8; font-size: 12px; font-weight: bold; border: 1px solid #3f3f4e;
                        border-radius: 8px; margin-top: 14px; padding-top: 10px; }
            QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 6px; }
            QLineEdit, QComboBox, QListWidget { background-color: #141418; color: #f4f4f5;
                border: 1px solid #3f3f4e; border-radius: 6px; padding: 5px 8px; font-size: 11px; }
            QLineEdit:focus, QComboBox:focus { border-color: #6366f1; }
            QPushButton { background-color: #272730; color: #e4e4e7; border: 1px solid #3f3f4e;
                border-radius: 6px; padding: 6px 14px; font-weight: bold; font-size: 11px; }
            QPushButton:hover { background-color: #3f3f4e; }
            QPushButton#saveBtn { background-color: #4f46e5; color: #ffffff; border: none; }
            QPushButton#saveBtn:hover { background-color: #6366f1; }
            QTabWidget::pane { border: 1px solid #3f3f4e; background: #1e1e24; }
            QTabBar::tab { background: #272730; color: #a1a1aa; padding: 8px 14px; border-top-left-radius: 6px;
                           border-top-right-radius: 6px; margin-right: 4px; }
            QTabBar::tab:selected { background: #1e1e24; color: #818cf8; border-bottom: 2px solid #818cf8; }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        header = QLabel("⚙️ Application & AI Provider Configuration")
        header.setStyleSheet("color: #818cf8; font-size: 13px; font-weight: bold; margin-bottom: 4px;")
        layout.addWidget(header)

        tabs = QTabWidget()

        # Theme Tab
        theme_tab = self._build_theme_tab()
        tabs.addTab(theme_tab, "🎨 Theme")

        # AI Provider Tab (provider endpoints & api keys)
        provider_tab = self._build_provider_tab()
        tabs.addTab(provider_tab, "🤖 AI Providers")

        # Separate Models Tab (independent Default & Fallback selection across ALL models)
        models_tab = self._build_models_tab()
        tabs.addTab(models_tab, "🧠 Models")

        # History Tab
        history_tab = self._build_history_tab()
        tabs.addTab(history_tab, "📜 History")

        # System Prompts Tab (per-button/customizable system prompt)
        system_prompts_tab = self._build_system_prompts_tab()
        tabs.addTab(system_prompts_tab, "📝 System Prompts")

        layout.addWidget(tabs)

        # Action button row
        btn_row = QHBoxLayout()
        cancel_btn = QPushButton("Cancel", self)
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("Save & Apply", self)
        save_btn.setObjectName("saveBtn")
        save_btn.clicked.connect(self.save)
        btn_row.addStretch()
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(save_btn)
        layout.addLayout(btn_row)

        self._load_saved_values()

    # ---- drag events (move dialog) ----
    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.LeftButton:
            self._drag_active = True
            self._drag_start_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent):
        if self._drag_active and self._drag_start_pos is not None:
            self.move(event.globalPosition().toPoint() - self._drag_start_pos)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent):
        if event.button() == Qt.LeftButton:
            self._drag_active = False
            self._drag_start_pos = None
        super().mouseReleaseEvent(event)    # ---- Theme Tab ----
    def _build_theme_tab(self):
        widget = QWidget()
        layout = QFormLayout(widget)
        layout.setSpacing(8)
        self.theme_combo = QComboBox(self)
        self.theme_combo.addItems(["system", "black", "white"])
        self.theme_combo.setCurrentText(self.config.get("theme", "system"))
        layout.addRow("UI Theme:", self.theme_combo)
        layout.addRow(QLabel("Restart the application for theme changes to take effect."))
        return widget

    # ---- AI Provider Tab (separate category) ----
    def _build_provider_tab(self):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setSpacing(12)

        # --- Active provider selection ---
        active_group = QGroupBox("Active AI Provider", self)
        active_layout = QFormLayout(active_group)
        active_layout.setSpacing(8)
        self.active_provider_combo = QComboBox(self)
        self.active_provider_combo.setEditable(False)
        active_layout.addRow("Active provider:", self.active_provider_combo)
        active_layout.addRow(QLabel("The provider the app uses for all AI actions."))
        layout.addWidget(active_group)

        # --- Provider profile editor (separate category) ---
        prof_group = QGroupBox("Provider Profile", self)
        prof_layout = QFormLayout(prof_group)
        prof_layout.setSpacing(8)

        self.provider_name_input = QLineEdit(self)
        self.provider_name_input.setPlaceholderText("e.g. Ollama Local, My OpenAI Compatible")
        prof_layout.addRow("Provider name:", self.provider_name_input)

        self.provider_type_combo = QComboBox(self)
        self.provider_type_combo.addItems(self.PROVIDER_TYPES)
        prof_layout.addRow("Provider type:", self.provider_type_combo)

        self.endpoint_input = QLineEdit(self)
        self.endpoint_input.setPlaceholderText("http://localhost:11434 or http://localhost:1234/v1 (not needed for Google)")
        prof_layout.addRow("API endpoint:", self.endpoint_input)

        self.api_key_input = QLineEdit(self)
        self.api_key_input.setPlaceholderText("API Key (required for OpenAI-compatible and Google)")
        self.api_key_input.setEchoMode(QLineEdit.Password)
        self.api_key_input.setVisible(False)
        prof_layout.addRow("API key:", self.api_key_input)

        # Track loaded models for the provider currently being edited
        self._editor_models: List[str] = []
        self.editor_models_info = QLabel("0 models cached", self)
        self.editor_models_info.setStyleSheet("color: #34d399; font-size: 11px;")
        prof_layout.addRow("Provider models:", self.editor_models_info)

        # action buttons for profile
        btn_row = QHBoxLayout()
        self.load_models_btn = QPushButton("⬇ Load models", self)
        self.load_models_btn.clicked.connect(self._load_provider_models)
        self.save_profile_btn = QPushButton("💾 Save Profile", self)
        self.save_profile_btn.clicked.connect(self._save_profile)
        self.del_profile_btn = QPushButton("🗑 Delete Profile", self)
        self.del_profile_btn.clicked.connect(self._delete_profile)
        self.clear_btn = QPushButton("Clear", self)
        self.clear_btn.clicked.connect(self._clear_profile_editor)
        for b in (self.load_models_btn, self.save_profile_btn, self.del_profile_btn, self.clear_btn):
            btn_row.addWidget(b)
        btn_row.addStretch()
        prof_layout.addRow(btn_row)

        layout.addWidget(prof_group)

        # --- Saved providers list ---
        list_group = QGroupBox("Saved Providers", self)
        list_layout = QVBoxLayout(list_group)
        self.provider_list = QListWidget(self)
        self.provider_list.currentItemChanged.connect(self._on_select_provider)
        self.provider_list.setMinimumHeight(120)
        list_layout.addWidget(self.provider_list)
        list_layout.addWidget(QLabel("Select a provider to edit its profile. Default & Fallback models are configured separately in the 'Models' tab."))
        layout.addWidget(list_group)

        # connections
        self.provider_type_combo.currentTextChanged.connect(self._on_provider_type_changed)
        self.active_provider_combo.currentTextChanged.connect(self._on_active_provider_changed)

        return widget

    # ---- Separate Models Tab (Default & Fallback across ALL providers) ----
    def _build_models_tab(self):
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setSpacing(12)

        info = QLabel(
            "Default and Fallback models are configured independently.\n"
            "Both dropdowns list ALL available models across every saved provider."
        )
        info.setWordWrap(True)
        info.setStyleSheet("color: #a1a1aa; font-size: 11px;")
        layout.addWidget(info)

        # Default Model Group
        default_group = QGroupBox("Default Model (Primary)", self)
        def_layout = QFormLayout(default_group)
        def_layout.setSpacing(8)
        self.default_model_combo = QComboBox(self)
        self.default_model_combo.setEditable(True)
        self.default_model_combo.setInsertPolicy(QComboBox.NoInsert)
        def_layout.addRow("Default model:", self.default_model_combo)
        self.default_provider_label = QLabel("—", self)
        self.default_provider_label.setStyleSheet("color: #818cf8; font-size: 11px;")
        def_layout.addRow("Provider:", self.default_provider_label)
        self.default_model_combo.currentIndexChanged.connect(
            lambda _i: self._update_model_provider_label(self.default_model_combo, self.default_provider_label)
        )
        layout.addWidget(default_group)

        # Fallback Model Group
        fallback_group = QGroupBox("Fallback Model (Auto-used if Default fails)", self)
        fb_layout = QFormLayout(fallback_group)
        fb_layout.setSpacing(8)
        self.fallback_model_combo = QComboBox(self)
        self.fallback_model_combo.setEditable(True)
        self.fallback_model_combo.setInsertPolicy(QComboBox.NoInsert)
        fb_layout.addRow("Fallback model:", self.fallback_model_combo)
        self.fallback_provider_label = QLabel("—", self)
        self.fallback_provider_label.setStyleSheet("color: #34d399; font-size: 11px;")
        fb_layout.addRow("Provider:", self.fallback_provider_label)
        self.fallback_model_combo.currentIndexChanged.connect(
            lambda _i: self._update_model_provider_label(self.fallback_model_combo, self.fallback_provider_label)
        )
        layout.addWidget(fallback_group)

        refresh_btn = QPushButton("🔄 Refresh All Available Models", self)
        refresh_btn.clicked.connect(self._refresh_all_model_combos)
        layout.addWidget(refresh_btn, alignment=Qt.AlignLeft)

        layout.addStretch()
        return widget

    def _update_model_provider_label(self, combo: QComboBox, label: QLabel):
        data = combo.currentData()
        if isinstance(data, tuple) and len(data) == 2:
            label.setText(str(data[0]))
        else:
            label.setText("auto-detect")

    def _collect_all_models(self) -> List[Tuple[str, str]]:
        """Return deduplicated (provider, model) pairs from ALL enabled saved providers."""
        providers = self.config.get("providers", {}) or {}
        items: List[Tuple[str, str]] = []
        seen = set()
        for pname, pcfg in providers.items():
            if not isinstance(pcfg, dict) or not pcfg.get("enabled", True):
                continue
            for m in (pcfg.get("models") or []):
                m_str = (m or "").strip()
                if m_str and (pname, m_str) not in seen:
                    seen.add((pname, m_str))
                    items.append((pname, m_str))
        return items

    def _combo_selection_to_pair(self, combo: QComboBox) -> Tuple[str, str]:
        """Extract (provider, model) from a model combobox."""
        idx = combo.currentIndex()
        text = combo.currentText().strip()
        if idx >= 0 and combo.itemText(idx).strip() == text:
            data = combo.itemData(idx)
            if isinstance(data, tuple) and len(data) == 2:
                return str(data[0]), str(data[1])
        # Support manual "provider / model" typing
        if " / " in text:
            p, m = text.split(" / ", 1)
            return p.strip(), m.strip()
        return "", text

    def _refresh_all_model_combos(self):
        """Populate both Default and Fallback comboboxes with ALL models across ALL providers."""
        cur_def = self._combo_selection_to_pair(self.default_model_combo) if hasattr(self, "default_model_combo") else ("", "")
        cur_fb = self._combo_selection_to_pair(self.fallback_model_combo) if hasattr(self, "fallback_model_combo") else ("", "")

        def_provider = cur_def[0] or self.config.get("default_provider", "")
        def_model = cur_def[1] or self.config.get("default_model", "")
        fb_provider = cur_fb[0] or self.config.get("fallback_provider", "")
        fb_model = cur_fb[1] or self.config.get("fallback_model", "")

        all_items = self._collect_all_models()

        for combo, target_p, target_m, allow_none in (
            (self.default_model_combo, def_provider, def_model, False),
            (self.fallback_model_combo, fb_provider, fb_model, True),
        ):
            combo.blockSignals(True)
            combo.clear()
            if allow_none:
                combo.addItem("(None)", ("", ""))
            selected_idx = -1
            for pname, mname in all_items:
                display = f"{pname} / {mname}"
                combo.addItem(display, (pname, mname))
                row = combo.count() - 1
                if mname == target_m and (not target_p or pname == target_p):
                    selected_idx = row
                elif selected_idx < 0 and target_m and mname == target_m:
                    selected_idx = row
            if selected_idx >= 0:
                combo.setCurrentIndex(selected_idx)
            elif target_m:
                combo.setEditText(f"{target_p} / {target_m}" if target_p else target_m)
            elif allow_none:
                combo.setCurrentIndex(0)
            combo.blockSignals(False)

        self._update_model_provider_label(self.default_model_combo, self.default_provider_label)
        self._update_model_provider_label(self.fallback_model_combo, self.fallback_provider_label)
    def _build_history_tab(self):
        widget = QWidget()
        layout = QFormLayout(widget)
        layout.setSpacing(8)
        self.history_success_only = QCheckBox("Store successful responses only", self)
        layout.addRow(self.history_success_only)
        self.history_initiated = QCheckBox("Store all initiated requests", self)
        layout.addRow(self.history_initiated)
        layout.addRow(QLabel("When enabled, all requests are captured in history, not just successful ones."))
        return widget

    # ---- System Prompts Tab ----
    def _build_system_prompts_tab(self):
        widget = QWidget()
        outer = QVBoxLayout(widget)
        outer.setSpacing(10)
        outer.setContentsMargins(0, 0, 0, 0)
        info = QLabel("Select an action to edit its system prompt. Defaults apply unless overridden.")
        info.setWordWrap(True)
        info.setStyleSheet("color: #a1a1aa; font-size: 11px; margin-bottom: 4px;")
        outer.addWidget(info)
        split = QHBoxLayout()
        split.setSpacing(10)
        split.setContentsMargins(0, 0, 0, 0)
        left = QWidget()
        left.setFixedWidth(230)
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(6)
        ll.addWidget(QLabel("Actions"))
        self.action_list = QListWidget(left)
        self.action_list.setFocusPolicy(Qt.NoFocus)
        self.action_list.setStyleSheet("QListWidget{background:#141418;border:none;outline:none;}QListWidget::item{background:transparent;color:#cbd5e1;padding:9px 12px;border-bottom:1px solid #1f1f2a;font-size:11.5px;}QListWidget::item:selected{background:#3f3f4e;color:#fff;border-left:3px solid #818cf8;}QListWidget::item:hover{background:#272730;}")
        ll.addWidget(self.action_list, 1)
        split.addWidget(left)
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(8)
        self.prompt_title = QLabel("Select an action")
        self.prompt_title.setStyleSheet("color:#818cf8;font-size:12px;font-weight:bold;")
        rl.addWidget(self.prompt_title)
        self.prompt_edit = QPlainTextEdit()
        self.prompt_edit.setPlaceholderText("System prompt…")
        self.prompt_edit.setStyleSheet("QPlainTextEdit{background:#0f0f14;color:#f4f4f5;border:1px solid #3f3f4e;border-radius:6px;padding:12px 14px;font-size:12px;line-height:1.5;}QPlainTextEdit:focus{border-color:#6366f1;}")
        self.prompt_edit.textChanged.connect(self._on_prompt_edited)
        rl.addWidget(self.prompt_edit, 1)
        reset_btn = QPushButton("Reset Default")
        reset_btn.setFixedSize(115, 32)
        reset_btn.setStyleSheet("QPushButton{background:#272730;color:#e4e4e7;border:1px solid #3f3f4e;border-radius:5px;font-size:11px;font-weight:600;}QPushButton:hover{background:#3f3f4e;}")
        reset_btn.clicked.connect(self._reset_system_prompt)
        rl.addWidget(reset_btn, alignment=Qt.AlignLeft)
        split.addWidget(right, 1)
        outer.addLayout(split, 1)
        br = QHBoxLayout()
        reset_all_btn = QPushButton("Reset All to Defaults")
        reset_all_btn.setFixedSize(150, 32)
        reset_all_btn.setStyleSheet("QPushButton{background:#272730;color:#e4e4e7;border:1px solid #3f3f4e;border-radius:5px;font-size:11px;font-weight:600;}QPushButton:hover{background:#3f3f4e;}")
        reset_all_btn.clicked.connect(self._reset_all_system_prompts)
        br.addWidget(reset_all_btn)
        br.addStretch()
        outer.addLayout(br)
        self.prompt_texts = {}
        self.prompt_defaults = {}
        self.current_action = None
        ask_default = "You are a helpful desktop assistant. Answer clearly and concisely. Do not output thinking tags or reasoning steps."
        action_rows = [("rewrite_short","Rewrite"),("rewrite_long","Rewrite (Long)"),("feather","Feather"),("grammar","Grammar"),("improve","Improve"),("professional","Professional"),("plan","Plan"),("explain","Explain"),("translate","Translate"),("summarize","Summary"),("bullet_points","Bullets"),("code_fix","Code Fix"),("details","Details"),("answer_mode","Answer"),("nearby_suggestion","Nearby Suggestion"),("writing_assist","Writing Assist"),("compare_diff","Diff"),("expand","Expand"),("enhance","Enhance"),("ask","Ask AI")]
        for action, label in action_rows:
            if action in ("rewrite_short","rewrite_long"):
                dp = OllamaService._ACTIONS.get("rewrite","")
                if action == "rewrite_long":
                    dp += "\nWrite a full, comprehensive rewrite that preserves all original detail."
            elif action == "ask":
                dp = ask_default
            else:
                dp = OllamaService._ACTIONS.get(action, ask_default)
            self.prompt_defaults[action] = dp
            sp = self.config.get("action_system_prompts",{}).get(action)
            self.prompt_texts[action] = sp if (isinstance(sp,str) and sp.strip()) else dp
            it = QListWidgetItem(label)
            it.setData(Qt.UserRole, action)
            self.action_list.addItem(it)
        self.action_list.currentItemChanged.connect(self._on_action_selected)
        if self.action_list.count() > 0:
            self.action_list.setCurrentRow(0)
        return widget

    def _on_action_selected(self, current, previous):
        if previous is not None:
            self.prompt_texts[previous.data(Qt.UserRole)] = self.prompt_edit.toPlainText()
        if current is None:
            return
        self.current_action = current.data(Qt.UserRole)
        self.prompt_title.setText(current.text())
        self.prompt_edit.blockSignals(True)
        self.prompt_edit.setPlainText(self.prompt_texts.get(self.current_action, self.prompt_defaults.get(self.current_action,"")))
        self.prompt_edit.blockSignals(False)

    def _on_prompt_edited(self):
        if self.current_action is None:
            return
        self.prompt_texts[self.current_action] = self.prompt_edit.toPlainText()

    def _reset_system_prompt(self):
        if self.current_action is None:
            return
        d = self.prompt_defaults.get(self.current_action,"")
        self.prompt_edit.setPlainText(d)
        self.prompt_texts[self.current_action] = d

    def _reset_all_system_prompts(self):
        for a in self.prompt_defaults:
            self.prompt_texts[a] = self.prompt_defaults[a]
        if self.current_action is not None:
            self.prompt_edit.setPlainText(self.prompt_defaults.get(self.current_action,""))
    # ---- saved values ----
    def _load_saved_values(self):
        self.theme_combo.setCurrentText(self.config.get("theme", "system"))
        self._refresh_provider_list()
        self._refresh_all_model_combos()
        self.history_success_only.setChecked(not self.config.get("history_store_success_only", False))
        self.history_initiated.setChecked(self.config.get("history_store_initiated", True))

    # ---- provider helpers ----
    def _provider_names(self):
        return list(self.config.get("providers", {}).keys())

    def _infer_type(self, name: str) -> str:
        cfg = self.config.get("providers", {}).get(name, {}) or {}
        if cfg.get("type"):
            return cfg["type"]
        return "ollama" if name.lower() == "ollama" else "openai-compatible"

    def _refresh_provider_list(self):
        self.active_provider_combo.blockSignals(True)
        self.provider_list.blockSignals(True)
        try:
            names = self._provider_names()
            self.active_provider_combo.clear()
            self.active_provider_combo.addItems(names)
            self.provider_list.clear()
            for name in names:
                cfg = self.config.get("providers", {}).get(name, {}) or {}
                endpoint = cfg.get("endpoint", "")
                ptype = cfg.get("type", self._infer_type(name))
                self.provider_list.addItem(f"{name}  ({ptype})  —  {endpoint}")
        finally:
            self.active_provider_combo.blockSignals(False)
            self.provider_list.blockSignals(False)

        names = self._provider_names()
        current = self.config.get("ai_provider", "")
        if current and current in names:
            self.active_provider_combo.setCurrentText(current)
        elif names:
            self.active_provider_combo.setCurrentText(names[0])
        if names:
            self._on_active_provider_changed(self.active_provider_combo.currentText())

    def _on_active_provider_changed(self, name: str):
        if not name or self._editing_provider is not None:
            return
        self._load_provider_into_editor(name)

    def _on_select_provider(self, current, previous):
        if current is None:
            return
        text = current.text()
        name = text.split("  (")[0].strip()
        if not name:
            return
        self._editing_provider = name
        self.active_provider_combo.blockSignals(True)
        self.active_provider_combo.setCurrentText(name)
        self.active_provider_combo.blockSignals(False)
        self._load_provider_into_editor(name)

    def _load_provider_into_editor(self, name: str):
        cfg = self.config.get("providers", {}).get(name, {}) or {}
        self.provider_name_input.setText(name)
        self.provider_type_combo.setCurrentText(cfg.get("type", self._infer_type(name)))
        self.endpoint_input.setText(cfg.get("endpoint", ""))
        self.api_key_input.setText(cfg.get("api_key", ""))
        self._editor_models = [m for m in (cfg.get("models") or []) if m]
        self.editor_models_info.setText(f"{len(self._editor_models)} model(s) cached")
        self._on_provider_type_changed(self.provider_type_combo.currentText())

    def _clear_profile_editor(self):
        self._editing_provider = None
        self.provider_list.clearSelection()
        self.provider_name_input.clear()
        self.provider_type_combo.setCurrentText("openai-compatible")
        self.endpoint_input.clear()
        self.api_key_input.clear()
        self._editor_models = []
        self.editor_models_info.setText("0 model(s) cached")
        self.api_key_input.setVisible(True)

    def _on_provider_type_changed(self, ptype: str):
        self.api_key_input.setVisible(ptype in ("openai-compatible", "google"))
        self.endpoint_input.setVisible(ptype != "google")
        if ptype == "google":
            self.endpoint_input.setText("https://generativelanguage.googleapis.com/v1beta")
        elif ptype == "ollama":
            self.endpoint_input.setText("http://localhost:11434")

    def _models_url(self, endpoint: str) -> str:
        base = endpoint.rstrip("/")
        if base.endswith("/v1"):
            return f"{base}/models"
        return f"{base}/v1/models"

    def _load_provider_models(self):
        """Load model list from the provider endpoint.

        Ollama -> /api/tags
        OpenAI-compatible -> /v1/models
        Google -> v1beta/models?key=<api_key>
        """
        ptype = self.provider_type_combo.currentText()
        endpoint = self.endpoint_input.text().strip()
        key = self.api_key_input.text().strip()

        if ptype == "google":
            if not key:
                QMessageBox.warning(self, "Error", "Please enter a Google API key")
                return
            url = f"{endpoint.rstrip('/')}/models?key={key}"
            headers = {}
        elif ptype == "ollama":
            if not endpoint:
                QMessageBox.warning(self, "Error", "Please enter an API endpoint URL")
                return
            url = f"{endpoint.rstrip('/')}/api/tags"
            headers = {}
        else:
            if not endpoint:
                QMessageBox.warning(self, "Error", "Please enter an API endpoint URL")
                return
            url = self._models_url(endpoint)
            headers = {"Content-Type": "application/json"}
            if key:
                headers["Authorization"] = f"Bearer {key}"

        self.load_models_btn.setText("\u23f3 Loading...")
        self.load_models_btn.setEnabled(False)
        QApplication.processEvents()
        try:
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=6) as r:
                data = json.loads(r.read().decode("utf-8"))

            models = []
            if ptype == "ollama":
                if isinstance(data, list):
                    models = [m.get("name") for m in data if isinstance(m, dict) and m.get("name")]
                elif isinstance(data, dict):
                    models = [m.get("name") for m in data.get("models", []) if isinstance(m, dict) and m.get("name")]
            elif ptype == "google":
                for m in data.get("models", []):
                    name = m.get("name", "") if isinstance(m, dict) else ""
                    if name:
                        models.append(name[len("models/"):] if name.startswith("models/") else name)
            else:
                models = [m.get("id") for m in data.get("data", []) if isinstance(m, dict) and m.get("id")]

            self._editor_models = [m for m in models if m]
            self.editor_models_info.setText(f"{len(self._editor_models)} model(s) loaded")
            edit_name = self.provider_name_input.text().strip()
            if edit_name:
                self.config.setdefault("providers", {})
                self.config["providers"].setdefault(edit_name, {})["models"] = list(self._editor_models)
            self._refresh_all_model_combos()
            if not models:
                QMessageBox.information(self, "Models", "No models returned from the endpoint.")
            self.load_models_btn.setText("\u2713 Models Loaded")
            self.load_models_btn.setEnabled(True)
        except Exception as e:
            self.load_models_btn.setText("\u2b07 Load models")
            self.load_models_btn.setEnabled(True)
            QMessageBox.warning(self, "Error", f"Failed to load models: {e}")

    def _profile_from_editor(self) -> dict:
        name = self.provider_name_input.text().strip()
        ptype = self.provider_type_combo.currentText()
        endpoint = self.endpoint_input.text().strip()
        models = list(getattr(self, "_editor_models", []))
        existing = self.config.get("providers", {}).get(name, {}) or {}
        provider_cfg = {
            "type": ptype,
            "enabled": True,
            "endpoint": endpoint,
            "models": models if models else list(existing.get("models") or []),
            "default_model": existing.get("default_model", ""),
            "fallback_model": existing.get("fallback_model", ""),
        }
        if ptype in ("openai-compatible", "google"):
            provider_cfg["api_key"] = self.api_key_input.text().strip()
        else:
            provider_cfg["api_key"] = ""
        return name, provider_cfg

    def _save_profile(self):
        name, provider_cfg = self._profile_from_editor()
        if not name:
            QMessageBox.warning(self, "Error", "Please enter a provider name")
            return
        if provider_cfg["type"] != "google" and not provider_cfg["endpoint"]:
            QMessageBox.warning(self, "Error", "Please enter an API endpoint URL")
            return

        self.config.setdefault("providers", {})
        self.config["providers"][name] = provider_cfg
        self._refresh_provider_list()
        self._refresh_all_model_combos()
        self.provider_name_input.setText(name)
        self._editing_provider = name
        QMessageBox.information(self, "Saved", f"Provider profile '{name}' saved.")

    def _delete_profile(self):
        name = self.provider_name_input.text().strip() or self.active_provider_combo.currentText()
        if not name:
            return
        providers = self.config.get("providers", {})
        if name not in providers:
            QMessageBox.warning(self, "Error", f"Provider profile '{name}' not found")
            return
        if len(providers) <= 1:
            QMessageBox.warning(self, "Error", "Cannot delete the last provider profile")
            return
        reply = QMessageBox.question(self, "Delete Profile",
                                     f"Delete provider profile '{name}'?",
                                     QMessageBox.Yes | QMessageBox.No)
        if reply != QMessageBox.Yes:
            return
        providers.pop(name, None)
        if self.config.get("ai_provider") == name:
            remaining = list(providers.keys())
            self.config["ai_provider"] = remaining[0] if remaining else "ollama"
        self._refresh_provider_list()
        self._clear_profile_editor()

    def save(self):
        provider = self.active_provider_combo.currentText().strip()
        if not provider:
            provider = "ollama"

        def_provider, default_model = self._combo_selection_to_pair(self.default_model_combo)
        fb_provider, fallback_model = self._combo_selection_to_pair(self.fallback_model_combo)
        if fallback_model == "(None)":
            fallback_model = ""
            fb_provider = ""

        # Persist the currently edited profile as well (Save & Apply also saves it)
        edit_name, edit_cfg = self._profile_from_editor()
        if edit_name and edit_cfg["endpoint"]:
            self.config.setdefault("providers", {})
            self.config["providers"][edit_name] = edit_cfg

        self.config["theme"] = self.theme_combo.currentText()
        self.config["ai_provider"] = provider
        if default_model:
            self.config["default_model"] = default_model
            self.config["default_provider"] = def_provider or provider
        self.config["fallback_model"] = fallback_model
        self.config["fallback_provider"] = fb_provider if fallback_model else ""

        # Persist per-action custom system prompts (only non-default overrides)
        action_prompts = {}
        for action, t in self.prompt_texts.items():
            v = t.strip()
            d = self.prompt_defaults.get(action, "")
            if v and v != d.strip():
                action_prompts[action] = t
        self.config["action_system_prompts"] = action_prompts

        self.config.setdefault("providers", {})

        try:
            cfg_path = os.path.join(os.path.dirname(__file__), "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(self.config, f, indent=2, ensure_ascii=False)
        except Exception:
            pass

        self.accept()

class QuickHelpDialog(QDialog):
    """Reference guide for keyboard shortcuts, commands, and smart features."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("💡 Win AI Helper — Quick Help & Reference")
        self.resize(520, 480)
        self.setStyleSheet("""
            QDialog { background-color: #1e1e24; color: #e4e4e7; font-family: 'Segoe UI', sans-serif; }
            QLabel { color: #e4e4e7; }
            QPushButton { background-color: #4f46e5; color: #ffffff; border: none; border-radius: 6px; padding: 6px 16px; font-weight: bold; }
            QPushButton:hover { background-color: #6366f1; }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")

        content = QWidget()
        c_layout = QVBoxLayout(content)
        c_layout.setContentsMargins(0, 0, 0, 0)
        c_layout.setSpacing(10)

        help_text = (
            "<h3>⚡ Global Shortcuts</h3>"
            "<ul>"
            "<li><b>Ctrl + Alt + G</b> — Open Spotlight Quick Bar</li>"
            "<li><b>Ctrl + Alt + X</b> — Process current clipboard selection with AI</li>"
            "<li><b>Ctrl + Alt + V</b> — Toggle Voice recording mode (Speech-to-Text)</li>"
            "<li><b>Esc</b> — Close or dismiss any active AI overlay</li>"
            "</ul>"
            "<hr style='border-color: #33333d;'>"
            "<h3>✨ Smart Actions</h3>"
            "<ul>"
            "<li><b>✍️ Rewrite</b> — Grammar and flow rewrite engine</li>"
            "<li><b>🪶 Feather</b> — Lighten, soften, and make text breezy, friendly, and natural</li>"
            "<li><b>🔤 Grammar</b> — Strict typo, punctuation, and grammar fixer without altering tone</li>"
            "<li><b>✨ Improve</b> — Enhance vocabulary, elegance, and clarity</li>"
            "<li><b>💼 Pro</b> — Executive corporate polish for emails, docs, and summaries</li>"
            "<li><b>📋 Plan</b> — Step-by-step actionable plan with milestones</li>"
            "<li><b>📖 Explain</b> — Friendly tutoring explanation in plain terms</li>"
            "<li><b>🌐 Translate</b> — Natural multi-language translation (10+ languages)</li>"
            "<li><b>📝 Summarize</b> — High-impact bullet points summary</li>"
            "<li><b>📑 Bullets</b> — Format unstructured notes into organized Markdown bullets</li>"
            "<li><b>💻 Code</b> — Debug, explain, and optimize code snippets</li>"
            "<li><b>💬 Answer</b> — Ultra-direct response without conversational padding</li>"
            "<li><b>⚖️ Diff</b> — Side-by-side comparison between two AI models</li>"
            "</ul>"
            "<hr style='border-color: #33333d;'>"
            "<h3>💡 Pro Tips</h3>"
            "<ul>"
            "<li><b>Mouse Drag Selection:</b> Highlight text anywhere in Windows to trigger the floating AI bar near your cursor.</li>"
            "<li><b>Auto Clipboard:</b> Leave the input box blank to automatically analyze your copied text.</li>"
            "<li><b>📌 Pin Window:</b> Click the Pin button to keep the window open while referencing other apps.</li>"
            "<li><b>📥 Paste to App:</b> Automatically restores focus and pastes the AI output directly back to your active editor.</li>"
            "<li><b>Up / Down History:</b> Press the Up arrow in the prompt field to recall previously executed queries.</li>"
            "<li><b>Custom Skills:</b> Switch output directives on the fly (Direct Answer, Tanglish, JSON, Code Only).</li>"
            "</ul>"
        )

        label = QLabel(help_text)
        label.setWordWrap(True)
        label.setTextFormat(Qt.RichText)
        label.setStyleSheet("font-size: 11px; line-height: 1.5;")
        c_layout.addWidget(label)

        scroll.setWidget(content)
        layout.addWidget(scroll, 1)

        close_btn = QPushButton("Got it!")
        close_btn.clicked.connect(self.accept)
        layout.addWidget(close_btn, 0, Qt.AlignRight)


# ── Add Skill Dialog ───────────────────────────────────────────────────────
class AddSkillDialog(QDialog):
    """Dialog for creating custom prompt directive skills."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("➕ Add Custom Skill Directive")
        self.setFixedSize(420, 260)
        self.setStyleSheet("""
            QDialog { background-color: #1e1e24; color: #e4e4e7; font-family: 'Segoe UI', sans-serif; }
            QLabel { color: #a1a1aa; font-size: 11px; font-weight: bold; }
            QLineEdit, QTextEdit { background-color: #141418; color: #f4f4f5; border: 1px solid #3f3f4e; border-radius: 6px; padding: 6px; font-size: 11px; }
            QPushButton { border-radius: 6px; padding: 6px 14px; font-weight: bold; font-size: 11px; }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(8)

        layout.addWidget(QLabel("Skill Name (e.g. 📄 Output Schema or 🎯 Strict Persona):"))
        self.name_input = QLineEdit(self)
        self.name_input.setPlaceholderText("Skill Name...")
        layout.addWidget(self.name_input)

        layout.addWidget(QLabel("System Directive Prompt:"))
        self.prompt_input = QTextEdit(self)
        self.prompt_input.setPlaceholderText("e.g. You are a senior editor. Return output strictly in JSON matching schema...")
        layout.addWidget(self.prompt_input)

        btn_box = QHBoxLayout()
        cancel_btn = QPushButton("Cancel", self)
        cancel_btn.setStyleSheet("background-color: #272730; color: #a1a1aa; border: 1px solid #3f3f4e;")
        cancel_btn.clicked.connect(self.reject)

        save_btn = QPushButton("Save Skill", self)
        save_btn.setStyleSheet("background-color: #6366f1; color: #ffffff; border: none;")
        save_btn.clicked.connect(self.accept)

        btn_box.addStretch()
        btn_box.addWidget(cancel_btn)
        btn_box.addWidget(save_btn)
        layout.addLayout(btn_box)

    def get_skill_data(self) -> Tuple[str, str]:
        return self.name_input.text().strip(), self.prompt_input.toPlainText().strip()


# ── History Dialog ─────────────────────────────────────────────────────────
class HistoryDialog(QDialog):
    """Dialog for browsing, searching, exporting, and managing past AI sessions."""

    def __init__(self, history_manager: HistoryManager, parent=None):
        super().__init__(parent)
        self.history_manager = history_manager
        self.setWindowTitle("📜 AI Interaction History")
        self.resize(620, 560)
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)

        self.setStyleSheet("""
            QDialog { background-color: #1e1e24; color: #e4e4e7; font-family: 'Segoe UI', sans-serif; }
            QLabel { font-family: 'Segoe UI', sans-serif; }
            QLineEdit, QComboBox { background-color: #141418; color: #f4f4f5; border: 1px solid #3f3f4e; border-radius: 6px; padding: 6px 8px; font-size: 11px; }
            QPushButton { border-radius: 5px; font-size: 11px; font-weight: 500; }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        # Top bar with Search, Action filter, Export, and Clear
        top_bar = QHBoxLayout()
        top_bar.setSpacing(6)

        self.search_input = QLineEdit(self)
        self.search_input.setPlaceholderText("🔍 Search prompts, responses, or models...")
        self.search_input.textChanged.connect(self.refresh_list)

        self.action_filter_combo = QComboBox(self)
        self.action_filter_combo.addItems([
            "All Actions", "Rewrite", "Feather", "Grammar", "Improve", "Pro",
            "Plan", "Explain", "Translate", "Summarize", "Bullets", "Code", "Ask", "Prompt"
        ])
        self.action_filter_combo.currentTextChanged.connect(self.refresh_list)

        export_btn = QPushButton("📥 Export", self)
        export_btn.setStyleSheet("background-color: #272730; color: #60a5fa; border: 1px solid #3f3f4e; padding: 5px 10px; font-weight: bold;")
        export_btn.clicked.connect(self._export_history)

        clear_btn = QPushButton("🗑 Clear", self)
        clear_btn.setStyleSheet("background-color: #272730; color: #ef4444; border: 1px solid #3f3f4e; padding: 5px 10px; font-weight: bold;")
        clear_btn.clicked.connect(self.clear_all)

        top_bar.addWidget(self.search_input, 1)
        top_bar.addWidget(self.action_filter_combo)
        top_bar.addWidget(export_btn)
        top_bar.addWidget(clear_btn)
        layout.addLayout(top_bar)

        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")

        self.scroll_content = QWidget()
        self.scroll_layout = QVBoxLayout(self.scroll_content)
        self.scroll_layout.setContentsMargins(0, 0, 0, 0)
        self.scroll_layout.setSpacing(10)
        self.scroll.setWidget(self.scroll_content)
        layout.addWidget(self.scroll, 1)

        self.refresh_list()

    def refresh_list(self):
        while self.scroll_layout.count() > 0:
            item = self.scroll_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        query = self.search_input.text().strip()
        act_filter = self.action_filter_combo.currentText()
        if act_filter == "All Actions":
            act_filter = ""

        items = self.history_manager.search(query=query, action_filter=act_filter)

        if not items:
            empty_lbl = QLabel("No history records match the current filter.", self.scroll_content)
            empty_lbl.setStyleSheet("color: #71717a; font-size: 12px; font-style: italic; margin: 30px 0;")
            empty_lbl.setAlignment(Qt.AlignCenter)
            self.scroll_layout.addWidget(empty_lbl)
        else:
            for item in items:
                self.scroll_layout.addWidget(self._create_item_card(item))

        self.scroll_layout.addStretch()

    def _create_item_card(self, item: dict) -> QFrame:
        card = QFrame(self.scroll_content)
        card.setStyleSheet("QFrame { background-color: #272730; border-radius: 8px; border: 1px solid #33333d; padding: 6px; }")
        card_layout = QVBoxLayout(card)
        card_layout.setSpacing(4)

        header = QHBoxLayout()
        act_name = item.get("action", "action").upper()
        badge = QLabel(f"⚡ {act_name}", card)
        badge.setStyleSheet("color: #818cf8; font-weight: bold; font-size: 10px; background: #3730a3; border-radius: 4px; padding: 2px 6px;")

        time_lbl = QLabel(item.get("timestamp", ""), card)
        time_lbl.setStyleSheet("color: #a1a1aa; font-size: 10px;")

        model_tag = item.get("model", "")
        model_lbl = QLabel(f"`{model_tag}`" if model_tag else "", card)
        model_lbl.setStyleSheet("color: #34d399; font-size: 10px;")

        del_btn = QPushButton("🗑", card)
        del_btn.setFixedSize(22, 22)
        del_btn.setStyleSheet("QPushButton { color: #a1a1aa; background: none; border: none; font-size: 12px; } QPushButton:hover { color: #ef4444; }")
        del_btn.clicked.connect(lambda checked, id_val=item.get("id"): self._delete_item(id_val))

        header.addWidget(badge)
        header.addWidget(time_lbl)
        if model_tag:
            header.addWidget(model_lbl)
        header.addStretch()
        header.addWidget(del_btn)
        card_layout.addLayout(header)

        prompt_text = item.get("prompt", "")
        prompt_hdr = QLabel("<b>User Prompt:</b>", card)
        prompt_hdr.setStyleSheet("color: #a5b4fc; font-size: 10px;")
        card_layout.addWidget(prompt_hdr)

        prompt_box = QTextEdit(card)
        prompt_box.setReadOnly(True)
        prompt_box.setFixedHeight(44)
        prompt_box.setPlainText(prompt_text)
        prompt_box.setStyleSheet("QTextEdit { background-color: #1c1c22; color: #e4e4e7; border: 1px solid #3730a3; border-radius: 5px; font-size: 11px; padding: 4px; }")
        card_layout.addWidget(prompt_box)

        resp_hdr = QLabel("<b>AI Response:</b>", card)
        resp_hdr.setStyleSheet("color: #34d399; font-size: 10px;")
        card_layout.addWidget(resp_hdr)

        resp_text = item.get("response", "")
        resp_box = QTextEdit(card)
        resp_box.setReadOnly(True)
        resp_box.setFixedHeight(75)
        resp_box.setPlainText(resp_text)
        resp_box.setStyleSheet("QTextEdit { background-color: #141418; color: #f4f4f5; border: 1px solid #1f1f24; border-radius: 5px; font-size: 11px; padding: 4px; }")
        card_layout.addWidget(resp_box)

        bot_row = QHBoxLayout()
        copy_prompt_btn = QPushButton("📋 Copy Prompt", card)
        copy_prompt_btn.setFixedHeight(22)
        copy_prompt_btn.setStyleSheet("QPushButton { background-color: #3730a3; color: #ffffff; padding: 2px 8px; } QPushButton:hover { background-color: #4f46e5; }")
        copy_prompt_btn.clicked.connect(lambda: self._copy_text(prompt_text, copy_prompt_btn, "Prompt"))

        copy_resp_btn = QPushButton("📋 Copy Response", card)
        copy_resp_btn.setFixedHeight(22)
        copy_resp_btn.setStyleSheet("QPushButton { background-color: #3f3f4e; color: #ffffff; padding: 2px 8px; } QPushButton:hover { background-color: #6366f1; }")
        copy_resp_btn.clicked.connect(lambda: self._copy_text(resp_text, copy_resp_btn, "Response"))

        bot_row.addWidget(copy_prompt_btn)
        bot_row.addStretch()
        bot_row.addWidget(copy_resp_btn)
        card_layout.addLayout(bot_row)

        return card

    def _copy_text(self, text: str, btn: QPushButton, label: str):
        if text:
            QApplication.clipboard().setText(text)
            btn.setText("✓ Copied!")
            QTimer.singleShot(1400, lambda: btn.setText(f"📋 Copy {label}"))

    def _delete_item(self, entry_id: str):
        if entry_id:
            self.history_manager.delete_entry(entry_id)
            self.refresh_list()

    def _export_history(self):
        default_name = f"Win_AI_Helper_History_{datetime.now().strftime('%Y%m%d_%H%M%S')}.md"
        path, _ = QFileDialog.getSaveFileName(self, "Export History to Markdown", default_name, "Markdown (*.md)")
        if path:
            self.history_manager.export_to_markdown(path)
            QMessageBox.information(self, "Export Successful", f"History exported successfully to:\n{path}")

    def clear_all(self):
        reply = QMessageBox.question(
            self, "Clear History",
            "Are you sure you want to delete all interaction history?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if reply == QMessageBox.Yes:
            self.history_manager.clear_history()
            self.refresh_list()


# ── Nearby Floating Suggestion Bar ─────────────────────────────────────────
class NearbySuggestionPopup(QWidget):
    """
    Sleek, non-intrusive floating popup that appears near the cursor on text selection
    or copy events, providing immediate inline AI suggestions and quick action chips.
    """
    expand_requested = Signal(str, str)

    def __init__(self, ollama_service, history_manager: Optional[HistoryManager] = None, parent=None):
        super().__init__(parent)
        self.ollama = ollama_service
        self.history_manager = history_manager or HistoryManager()
        self.selected_text = ""
        self.worker = None
        self.suggest_worker = None
        self._last_action = "nearby"
        self._last_prompt = ""
        self._last_entry_id = ""
        self._is_pinned = False
        self._source_hwnd = None

        self.think_filter = ThinkFilter(on_thinking_state_change=self._on_thinking_state_changed)
        self.suggest_filter = ThinkFilter()

        self.setWindowFlags(Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setFocusPolicy(Qt.StrongFocus)
        self.init_ui()

    def focusOutEvent(self, event):
        if not self._is_pinned:
            self.hide()
        super().focusOutEvent(event)

    def _show_toast(self, message: str):
        popup = QDialog(self, Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnTopHint)
        popup.setAttribute(Qt.WA_TranslucentBackground)
        layout = QVBoxLayout(popup)
        label = QLabel(message, popup)
        label.setStyleSheet("color: #a5b4fc; background-color: #1a1a20; padding: 6px 10px; border-radius: 6px; border: 1px solid #4338ca; font-weight: bold;")
        layout.addWidget(label)
        pos = QCursor.pos()
        popup.move(pos + QPoint(15, 15))
        popup.show()
        QTimer.singleShot(1400, popup.close)

    def init_ui(self):
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(4, 4, 4, 4)

        self.card = QFrame(self)
        self.card.setStyleSheet("QFrame { background-color: #1a1a20; border-radius: 10px; border: 1px solid #4338ca; }")
        card_layout = QVBoxLayout(self.card)
        card_layout.setContentsMargins(8, 8, 8, 8)
        card_layout.setSpacing(6)

        # ── Compact Suggestion Mode Bar ──
        self.suggest_frame = QFrame(self.card)
        self.suggest_frame.setStyleSheet("QFrame { background-color: #1a1a2e; border: 1px solid #4338ca; border-radius: 6px; }")
        self.suggest_frame.hide()

        sg_layout = QHBoxLayout(self.suggest_frame)
        sg_layout.setContentsMargins(6, 4, 6, 4)
        sg_layout.setSpacing(6)

        self.suggest_label = QLabel("", self.suggest_frame)
        self.suggest_label.setWordWrap(True)
        self.suggest_label.setFixedWidth(330)
        self.suggest_label.setStyleSheet("color: #a5b4fc; font-size: 11px; border: none;")
        self.suggest_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.suggest_label.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        sg_layout.addWidget(self.suggest_label, 1)

        self.suggest_apply_btn = QPushButton("✔ Apply", self.suggest_frame)
        self.suggest_apply_btn.setFixedHeight(24)
        self.suggest_apply_btn.setEnabled(False)
        self.suggest_apply_btn.setStyleSheet("""
            QPushButton { background-color: #4f46e5; color: #ffffff; border-radius: 5px; padding: 2px 9px; font-size: 11px; font-weight: bold; }
            QPushButton:hover { background-color: #6366f1; }
            QPushButton:disabled { background-color: #3f3f56; color: #71717a; }
        """)
        self.suggest_apply_btn.clicked.connect(self._apply_selection_suggestion)
        sg_layout.addWidget(self.suggest_apply_btn)

        self.suggest_copy_btn = QPushButton("📋", self.suggest_frame)
        self.suggest_copy_btn.setFixedSize(28, 24)
        self.suggest_copy_btn.setEnabled(False)
        self.suggest_copy_btn.setStyleSheet("""
            QPushButton { background-color: #272730; color: #e4e4e7; border-radius: 5px; font-size: 11px; }
            QPushButton:hover { background-color: #3f3f4e; }
            QPushButton:disabled { color: #52525b; }
        """)
        self.suggest_copy_btn.clicked.connect(self._copy_selection_suggestion)
        sg_layout.addWidget(self.suggest_copy_btn)

        # ↗️ More Actions button (documented in README, now fully implemented!)
        self.suggest_more_btn = QPushButton("↗️", self.suggest_frame)
        self.suggest_more_btn.setFixedSize(28, 24)
        self.suggest_more_btn.setToolTip("Open full action chips & prompt bar")
        self.suggest_more_btn.setStyleSheet("""
            QPushButton { background-color: #272730; color: #60a5fa; border-radius: 5px; font-size: 12px; font-weight: bold; }
            QPushButton:hover { background-color: #3f3f4e; }
        """)
        self.suggest_more_btn.clicked.connect(self._enter_full_view)
        sg_layout.addWidget(self.suggest_more_btn)

        self.suggest_dismiss_btn = QPushButton("✕", self.suggest_frame)
        self.suggest_dismiss_btn.setFixedSize(24, 24)
        self.suggest_dismiss_btn.setStyleSheet("QPushButton { color: #a1a1aa; background: none; border: none; font-size: 11px; font-weight: bold; } QPushButton:hover { color: #ef4444; }")
        self.suggest_dismiss_btn.clicked.connect(self.hide)
        sg_layout.addWidget(self.suggest_dismiss_btn)

        card_layout.addWidget(self.suggest_frame)

        # ── Full View Header Row ──
        header_row = QHBoxLayout()
        header_row.setSpacing(6)

        self.model_combo = QComboBox(self.card)
        self.model_combo.setToolTip("Active AI Model")
        self.model_combo.setStyleSheet("""
            QComboBox { background-color: #2e2a52; color: #a5b4fc; border: 1px solid #4338ca; border-radius: 5px; padding: 2px 6px; font-size: 10px; font-weight: bold; max-width: 140px; }
            QComboBox::drop-down { border: none; }
            QComboBox QAbstractItemView { background-color: #1a1a20; color: #e4e4e7; selection-background-color: #3f3f56; }
        """)
        self.refresh_model_dropdown()
        self.model_combo.currentTextChanged.connect(self._on_model_changed)

        self.preview_label = QLabel("Selected text...", self.card)
        self.preview_label.setStyleSheet("color: #e4e4e7; font-size: 11px; font-weight: 500;")
        self.preview_label.setWordWrap(False)
        self.preview_label.setMaximumWidth(300)

        self.pin_btn = QPushButton("📌", self.card)
        self.pin_btn.setFixedSize(20, 20)
        self.pin_btn.setCheckable(True)
        self.pin_btn.setToolTip("Pin window (Stay Open)")
        self.pin_btn.setStyleSheet("QPushButton { color: #a1a1aa; border: none; font-size: 11px; background: none; } QPushButton:checked { color: #34d399; font-weight: bold; }")
        self.pin_btn.clicked.connect(self._toggle_pin)

        close_btn = QPushButton("✕", self.card)
        close_btn.setFixedSize(20, 20)
        close_btn.setStyleSheet("QPushButton { color: #a1a1aa; border: none; font-size: 11px; background: none; font-weight: bold; } QPushButton:hover { color: #ef4444; }")
        close_btn.clicked.connect(self.hide)

        header_row.addWidget(self.model_combo)
        header_row.addWidget(self.preview_label, 1)
        header_row.addWidget(self.pin_btn)
        header_row.addWidget(close_btn)
        self._header_widgets = [self.model_combo, self.preview_label, self.pin_btn, close_btn]
        card_layout.addLayout(header_row)

        # ── Full View Action Chips ──
        self.chips_layout = QHBoxLayout()
        self.chips_layout.setSpacing(4)
        action_chips = [
            ("✍️ Rewrite", "rewrite_short"),
            ("🪶 Feather", "feather"),
            ("🔤 Grammar", "grammar"),
            ("✨ Improve", "improve"),
            ("💼 Pro", "professional"),
            ("🌐 Translate", "translate"),
            ("📝 Summary", "summarize"),
            ("📑 Bullets", "bullet_points"),
            ("📖 Explain", "explain"),
            ("💬 Answer", "answer_mode"),
            ("⚖️ Diff", "compare_diff"),
            ("💬 Ask AI", "ask"),
            ("📋 Copy", "copy"),
            ("💡 Help", "quick_help"),
        ]
        self.chip_buttons = []
        for label, act in action_chips:
            btn = QPushButton(label, self.card)
            btn.setFixedHeight(24)
            btn.setStyleSheet("""
                QPushButton { background-color: #272730; color: #e4e4e7; border: 1px solid #3f3f56; border-radius: 5px; padding: 2px 7px; font-size: 10px; font-weight: 600; }
                QPushButton:hover { background-color: #4338ca; color: #ffffff; border-color: #6366f1; }
            """)
            btn.clicked.connect(lambda checked, a=act: self.on_chip_clicked(a))
            self.chips_layout.addWidget(btn)
            self.chip_buttons.append(btn)
        card_layout.addLayout(self.chips_layout)

        # ── Full View Ask Row ──
        self.ask_container = QWidget(self.card)
        ask_layout = QHBoxLayout(self.ask_container)
        ask_layout.setContentsMargins(0, 2, 0, 2)
        ask_layout.setSpacing(4)

        self.ask_input = HistoryLineEdit(self.history_manager, self.ask_container)
        self.ask_input.setPlaceholderText("Ask AI about this text... (Up/Down for history)")
        self.ask_input.setStyleSheet("""
            QLineEdit { background-color: #121216; color: #f4f4f5; border: 1px solid #3f3f56; border-radius: 5px; padding: 4px 8px; font-size: 11px; }
            QLineEdit:focus { border: 1px solid #6366f1; }
        """)
        self.ask_input.returnPressed.connect(self.submit_ask)

        send_btn = QPushButton("Send", self.ask_container)
        send_btn.setFixedHeight(24)
        send_btn.setStyleSheet("""
            QPushButton { background-color: #4f46e5; color: #ffffff; border-radius: 5px; padding: 2px 10px; font-size: 10px; font-weight: bold; }
            QPushButton:hover { background-color: #6366f1; }
        """)
        send_btn.clicked.connect(self.submit_ask)

        ask_layout.addWidget(self.ask_input)
        ask_layout.addWidget(send_btn)
        self.ask_container.hide()
        card_layout.addWidget(self.ask_container)

        # ── Output View & Status Row ──
        self.output_view = QTextEdit(self.card)
        self.output_view.setReadOnly(True)
        self.output_view.setFixedHeight(120)
        self.output_view.setStyleSheet("""
            QTextEdit { background-color: #121216; color: #e4e4e7; border: 1px solid #272730; border-radius: 5px; padding: 6px; font-size: 11px; line-height: 1.4; }
        """)
        self.output_view.hide()
        card_layout.addWidget(self.output_view)

        status_row = QHBoxLayout()
        self.status_label = QLabel("", self.card)
        self.status_label.setStyleSheet("color: #a1a1aa; font-size: 10px;")
        self.status_label.hide()

        self.apply_output_btn = QPushButton("✔ Insert / Replace", self.card)
        self.apply_output_btn.setFixedHeight(22)
        self.apply_output_btn.setStyleSheet("""
            QPushButton { background-color: #4f46e5; color: #ffffff; border-radius: 4px; padding: 2px 8px; font-size: 10px; font-weight: bold; }
            QPushButton:hover { background-color: #6366f1; }
        """)
        self.apply_output_btn.clicked.connect(self._apply_full_output)
        self.apply_output_btn.hide()

        status_row.addWidget(self.status_label)
        status_row.addStretch()
        status_row.addWidget(self.apply_output_btn)
        card_layout.addLayout(status_row)

        main_layout.addWidget(self.card)

    def _toggle_pin(self):
        self._is_pinned = self.pin_btn.isChecked()
        if self._is_pinned:
            self.pin_btn.setText("📌 (Pinned)")
        else:
            self.pin_btn.setText("📌")

    def refresh_model_dropdown(self):
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        all_items = self.ollama.get_all_provider_models(include_live=False)
        active_model = self.ollama.get_model_name()
        active_provider = self.ollama.get_provider_name()
        if not all_items:
            all_items = [(active_provider, active_model)]
        selected_idx = -1
        for pname, mname in all_items:
            self.model_combo.addItem(f"⚡ {pname} / {mname}", (pname, mname))
            row = self.model_combo.count() - 1
            if mname == active_model and pname == active_provider:
                selected_idx = row
            elif selected_idx < 0 and mname == active_model:
                selected_idx = row
        if selected_idx >= 0:
            self.model_combo.setCurrentIndex(selected_idx)
        self.model_combo.blockSignals(False)

    def _on_model_changed(self, text: str):
        if not text:
            return
        data = self.model_combo.currentData()
        if isinstance(data, tuple) and len(data) == 2:
            self.ollama.set_model(str(data[1]), provider=str(data[0]))
        else:
            model_name = text.replace("⚡ ", "").strip()
            if " / " in model_name:
                p, m = model_name.split(" / ", 1)
                self.ollama.set_model(m.strip(), provider=p.strip())
            else:
                self.ollama.set_model(model_name)

    def _set_view_visible(self, suggestion_mode: bool):
        self.suggest_frame.setVisible(suggestion_mode)
        for wdg in self._header_widgets:
            wdg.setVisible(not suggestion_mode)
        for btn in self.chip_buttons:
            btn.setVisible(not suggestion_mode)
        if not suggestion_mode:
            self.ask_container.hide()
            self.output_view.hide()
            self.status_label.hide()
            self.apply_output_btn.hide()
            self.output_view.clear()

        if bool(self.windowFlags() & Qt.WindowDoesNotAcceptFocus) != suggestion_mode:
            self.setWindowFlag(Qt.WindowDoesNotAcceptFocus, suggestion_mode)
        self.setAttribute(Qt.WA_ShowWithoutActivating, suggestion_mode)

    def _enter_suggestion_mode(self):
        self._set_view_visible(True)
        self.suggest_label.setText("✍️ Checking…")
        self.suggest_apply_btn.setEnabled(False)
        self.suggest_copy_btn.setEnabled(False)

    def _enter_full_view(self):
        self.refresh_model_dropdown()
        self._set_view_visible(False)
        trunc = self.selected_text.replace("\n", " ").strip()
        if len(trunc) > 35:
            trunc = trunc[:35] + "..."
        words = len(self.selected_text.split())
        self.preview_label.setText(f"📋 \"{trunc}\" ({words}w)")
        self.adjustSize()

    def _current_suggestion(self) -> str:
        sug = self.suggest_label.text().strip()
        sug = re.sub(r"^(?:\s*[✨⭐]\s*)+", "", sug).strip()
        if not sug or sug == "✍️ Checking…":
            return ""
        return sug

    def _copy_selection_suggestion(self):
        sug = self._current_suggestion()
        if sug and self.suggest_copy_btn.isEnabled():
            QApplication.clipboard().setText(sug)
            self.suggest_copy_btn.setText("✓")
            QTimer.singleShot(1200, lambda: self.suggest_copy_btn.setText("📋"))
            self._show_toast("✅ Copied suggestion to clipboard")

    def _apply_selection_suggestion(self):
        sug = self._current_suggestion()
        if not sug or not self.suggest_apply_btn.isEnabled():
            return
        self.expand_requested.emit("", sug)
        src_hwnd = self._source_hwnd
        self.hide()
        paste_text_to_window(src_hwnd, sug)

    def _apply_full_output(self):
        text = self.output_view.toPlainText().strip()
        if text:
            src_hwnd = self._source_hwnd
            self.hide()
            paste_text_to_window(src_hwnd, text)

    def on_chip_clicked(self, action: str):
        if action == "copy":
            content = self.output_view.toPlainText().strip() or self.selected_text
            if content:
                QApplication.clipboard().setText(content)
                self.status_label.setText("✓ Copied to clipboard")
                self.status_label.show()
                QTimer.singleShot(1400, self.hide)
            return

        if action == "quick_help":
            QuickHelpDialog(self).exec_()
            return

        if action == "ask":
            self.ask_container.show()
            self.ask_input.setFocus()
            self.adjustSize()
            return

        self.run_ai_action(action)

    def submit_ask(self):
        prompt = self.ask_input.text().strip()
        if not prompt:
            return
        self._last_action = "ask"
        self._last_prompt = f"{self.selected_text} -> {prompt}"
        combined_prompt = f"Context text:\n{self.selected_text}\n\nQuestion/Instruction: {prompt}"
        sys_prompt, _ = self.ollama.get_action_prompt("ask", combined_prompt)
        self._execute_streaming_action(combined_prompt, sys_prompt, "ask")

    def run_ai_action(self, action: str):
        self._last_action = action
        self._last_prompt = self.selected_text
        sys_prompt, prompt = self.ollama.get_action_prompt(action, self.selected_text)
        self._execute_streaming_action(prompt, sys_prompt, action)

    def _execute_streaming_action(self, prompt: str, system_prompt: str, action: str):
        if self.worker and self.worker.isRunning():
            try:
                self.worker.terminate()
                self.worker.wait(300)
            except Exception:
                pass

        self.output_view.clear()
        self.output_view.show()
        self.status_label.setText("💭 Generating…")
        self.status_label.show()
        self.apply_output_btn.hide()
        self.think_filter.reset()
        self.adjustSize()

        model = self.ollama.get_model_for_action(action)
        temp = self.ollama._get_temperature_for_prompt(system_prompt)

        # Log started state in history
        self._last_entry_id = self.history_manager.add_started_entry(action, prompt, model=model)

        def _gen():
            if action == "compare_diff":
                yield self.ollama.generate_diff(prompt, system_prompt, temperature=temp)
            else:
                yield from self.ollama.stream_generate(prompt, system_prompt=system_prompt, model=model, temperature=temp)

        self.worker = WorkerThread(_gen)
        self.worker.chunk_received.connect(self._append_chunk)
        self.worker.finished.connect(self._on_finished)
        self.worker.start()

    def _append_chunk(self, chunk: str):
        filtered = self.think_filter.process_chunk(chunk)
        if filtered:
            self.output_view.insertPlainText(filtered)
            sb = self.output_view.verticalScrollBar()
            sb.setValue(sb.maximum())

    def _on_finished(self):
        flushed = self.think_filter.flush()
        if flushed:
            self.output_view.insertPlainText(flushed)

        full = self.output_view.toPlainText()
        cleaned = clean_think_text(full)
        if cleaned != full:
            self.output_view.setPlainText(cleaned)

        if cleaned:
            self.history_manager.add_entry(
                self._last_action,
                self._last_prompt,
                cleaned,
                model=self.ollama.get_model_name(),
                entry_id=self._last_entry_id
            )
            self.apply_output_btn.show()

        self.status_label.setText("✓ Ready")
        self.adjustSize()

    def _on_thinking_state_changed(self, is_thinking: bool):
        if is_thinking:
            self.status_label.setText("💭 Thinking...")
        else:
            self.status_label.setText("⚡ Responding...")

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.hide()
        else:
            super().keyPressEvent(event)

    def show_near_position(self, text: str, x: Optional[int] = None, y: Optional[int] = None, trigger_type: str = "selection"):
        if not text or not text.strip():
            return

        # Snapshot active foreground window handle before we show
        try:
            self._source_hwnd = int(ctypes.windll.user32.GetForegroundWindow() or 0)
        except Exception:
            self._source_hwnd = None

        self.selected_text = text.strip()
        if self.suggest_worker and self.suggest_worker.isRunning():
            try:
                self.suggest_worker.terminate()
                self.suggest_worker.wait(200)
            except Exception:
                pass

        self._enter_suggestion_mode()
        self._position_near(x, y)
        self._generate_suggestion()

    def _position_near(self, x: Optional[int] = None, y: Optional[int] = None):
        try:
            if x is None or y is None or (x == 0 and y == 0):
                cursor_pos = QCursor.pos()
            else:
                cursor_pos = QPoint(x, y)

            screen = QGuiApplication.screenAt(cursor_pos) or QApplication.primaryScreen()
            geo = screen.availableGeometry()

            w = self.width() or 380
            h = self.height() or 130

            px = min(cursor_pos.x() + 15, geo.right() - w - 10)
            py = min(cursor_pos.y() + 15, geo.bottom() - h - 10)
            px = max(geo.left() + 10, px)
            py = max(geo.top() + 10, py)

            self.move(px, py)
        except Exception:
            pass

        self.show()
        self.raise_()

    def _generate_suggestion(self):
        self._last_action = "nearby_suggestion"
        self._last_prompt = self.selected_text
        sys_prompt, prompt = self.ollama.get_action_prompt("nearby_suggestion", self.selected_text)
        model = self.ollama.get_model_for_action("nearby_suggestion")
        temp = self.ollama._get_temperature_for_prompt(sys_prompt)

        def _gen():
            yield from self.ollama.stream_generate(prompt, system_prompt=sys_prompt, model=model, temperature=temp)

        if self.suggest_worker and self.suggest_worker.isRunning():
            try:
                self.suggest_worker.terminate()
                self.suggest_worker.wait(200)
            except Exception:
                pass

        self.suggest_label.setText("")
        self.suggest_filter.reset()
        self.suggest_worker = WorkerThread(_gen)
        self.suggest_worker.chunk_received.connect(self._append_suggestion_chunk)
        self.suggest_worker.finished.connect(self._on_suggestion_finished)
        self.suggest_worker.start()

    def _append_suggestion_chunk(self, chunk: str):
        filtered = self.suggest_filter.process_chunk(chunk)
        if filtered:
            self.suggest_label.setText(self.suggest_label.text() + filtered)
            self.adjustSize()

    def _on_suggestion_finished(self):
        flushed = self.suggest_filter.flush()
        if flushed:
            self.suggest_label.setText(self.suggest_label.text() + flushed)
        sug = self._current_suggestion()
        if sug:
            self.suggest_apply_btn.setEnabled(True)
            self.suggest_copy_btn.setEnabled(True)
            self.status_label.setText("✓ Ready")
            self.status_label.show()
        else:
            self.suggest_label.setText("✗ No suggestion generated")
        self.adjustSize()


# ── Spotlight AI Helper Main Window ────────────────────────────────────────
class AIHelperWindow(QWidget):
    """
    Spotlight-style desktop AI helper window triggered via hotkey (Ctrl+Alt+G)
    or from the Windows system tray.
    """

    def __init__(self, ollama_service, audio_service, image_service, config: dict, history_manager: Optional[HistoryManager] = None):
        super().__init__()
        self.ollama = ollama_service
        self.audio = audio_service
        self.image = image_service
        self.config = config
        self.history_manager = history_manager or HistoryManager()
        self.skill_manager = SkillManager()

        self.selected_text = ""
        self._current_action_name = "prompt"
        self._current_user_input = ""
        self._last_entry_id = ""
        self._last_active_hwnd = None
        self._drag_active = False
        self._drag_start_pos = None
        self._is_pinned = False
        self._base_font_size = 12

        self.think_filter = ThinkFilter(on_thinking_state_change=self._on_thinking_state_changed)
        self.worker: Optional[WorkerThread] = None

        self.init_ui()
        self._detect_clipboard()
        self._apply_theme(self.config.get("theme", "system"))

    def _apply_theme(self, theme_name: str):
        app = QApplication.instance()
        if not app:
            return
        if theme_name == "white":
            app.setStyleSheet("""
                QWidget { background: #f8fafc; color: #0f172a; font-family: 'Segoe UI', sans-serif; }
                QLineEdit, QTextEdit, QComboBox, QFrame { background: #ffffff; color: #0f172a; border: 1px solid #cbd5e1; }
                QLabel { color: #0f172a; }
                QPushButton { background: #e2e8f0; color: #0f172a; }
            """)
        elif theme_name == "black":
            app.setStyleSheet("""
                QWidget { background: #09090b; color: #f4f4f5; font-family: 'Segoe UI', sans-serif; }
                QLineEdit, QTextEdit, QComboBox, QFrame { background: #18181b; color: #f4f4f5; border: 1px solid #27272a; }
                QLabel { color: #f4f4f5; }
                QPushButton { background: #27272a; color: #f4f4f5; }
            """)
        else:
            app.setStyleSheet("")

    def init_ui(self):
        self.setWindowFlags(Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.resize(680, 520)

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(8, 8, 8, 8)

        self.card = QFrame(self)
        self.card.setStyleSheet("QFrame { background-color: #1e1e24; border-radius: 12px; border: 1px solid #33333d; }")
        card_layout = QVBoxLayout(self.card)
        card_layout.setSpacing(6)
        card_layout.setContentsMargins(10, 10, 10, 10)

        # ── Top Bar ──
        top_bar = QHBoxLayout()
        self.title_label = QLabel("⚡ Win AI Helper", self.card)
        self.title_label.setStyleSheet("color: #9d8ec1; font-weight: bold; font-size: 13px; border: none;")

        self.model_combo = QComboBox(self.card)
        self.model_combo.setToolTip("Active AI Model")
        self.model_combo.setStyleSheet("""
            QComboBox { background-color: #272730; color: #818cf8; border: 1px solid #3f3f4e; border-radius: 6px; padding: 2px 6px; font-size: 10px; font-weight: bold; }
            QComboBox::drop-down { border: none; }
            QComboBox QAbstractItemView { background-color: #1e1e24; color: #e4e4e7; selection-background-color: #3f3f4e; }
        """)
        self.refresh_model_dropdown()
        self.model_combo.currentTextChanged.connect(self._on_model_changed)

        self.skill_combo = QComboBox(self.card)
        self.skill_combo.setToolTip("Select Custom Skill / Output Directive")
        self.skill_combo.setStyleSheet("""
            QComboBox { background-color: #272730; color: #34d399; border: 1px solid #3f3f4e; border-radius: 6px; padding: 2px 6px; font-size: 10px; font-weight: bold; }
            QComboBox::drop-down { border: none; }
            QComboBox QAbstractItemView { background-color: #1e1e24; color: #e4e4e7; selection-background-color: #3f3f4e; }
        """)
        self.refresh_skill_dropdown()
        self.skill_combo.activated.connect(self._on_skill_selected)

        self.rag_btn = QPushButton("📚 RAG", self.card)
        self.rag_btn.setFixedHeight(22)
        self.rag_btn.setToolTip("Open Knowledge Base / RAG Manager (add files, folders, documents, text)")
        self.rag_btn.setStyleSheet("QPushButton { background-color: #272730; color: #a5b4fc; border: 1px solid #3f3f4e; border-radius: 6px; padding: 2px 8px; font-size: 10px; font-weight: bold; } QPushButton:hover { background-color: #4338ca; color: #ffffff; }")
        self.rag_btn.clicked.connect(self.open_rag_window)

        self.settings_btn = QPushButton("⚙ Settings", self.card)
        self.settings_btn.setFixedHeight(22)
        self.settings_btn.setStyleSheet("QPushButton { background-color: #272730; color: #fbbf24; border: 1px solid #3f3f4e; border-radius: 6px; padding: 2px 8px; font-size: 10px; font-weight: bold; } QPushButton:hover { background-color: #3f3f4e; }")
        self.settings_btn.clicked.connect(self.open_settings)

        self.help_btn = QPushButton("💡 Help", self.card)
        self.help_btn.setFixedHeight(22)
        self.help_btn.setStyleSheet("QPushButton { background-color: #272730; color: #7dd3fc; border: 1px solid #3f3f4e; border-radius: 6px; padding: 2px 8px; font-size: 10px; font-weight: bold; } QPushButton:hover { background-color: #3f3f4e; }")
        self.help_btn.clicked.connect(self.show_quick_help)

        hist_btn = QPushButton("📜 History", self.card)
        hist_btn.setFixedHeight(22)
        hist_btn.setStyleSheet("QPushButton { background-color: #272730; color: #fbbf24; border: 1px solid #3f3f4e; border-radius: 6px; padding: 2px 8px; font-size: 10px; font-weight: bold; } QPushButton:hover { background-color: #3f3f4e; }")
        hist_btn.clicked.connect(self.show_history_dialog)

        self.pin_btn = QPushButton("📌", self.card)
        self.pin_btn.setFixedSize(22, 22)
        self.pin_btn.setCheckable(True)
        self.pin_btn.setToolTip("Pin window (Stay Open)")
        self.pin_btn.setStyleSheet("QPushButton { color: #a1a1aa; border: none; font-size: 12px; background: none; } QPushButton:checked { color: #34d399; font-weight: bold; }")
        self.pin_btn.clicked.connect(self._toggle_pin)

        close_btn = QPushButton("✕", self.card)
        close_btn.setFixedSize(24, 24)
        close_btn.setStyleSheet("QPushButton { color: #a1a1aa; border: none; font-size: 13px; background: none; } QPushButton:hover { color: #ef4444; }")
        close_btn.clicked.connect(self.hide)

        top_bar.addWidget(self.title_label)
        top_bar.addStretch()
        top_bar.addWidget(self.model_combo)
        top_bar.addWidget(self.skill_combo)
        top_bar.addWidget(self.rag_btn)
        top_bar.addWidget(self.settings_btn)
        top_bar.addWidget(self.help_btn)
        top_bar.addWidget(hist_btn)
        top_bar.addWidget(self.pin_btn)
        top_bar.addWidget(close_btn)
        card_layout.addLayout(top_bar)

        # ── Context Bar (Preview of Selected / Clipboard Text) ──
        self.ctx_frame = QFrame(self.card)
        self.ctx_frame.setStyleSheet("QFrame { background-color: #272730; border-radius: 6px; padding: 6px; }")
        ctx_layout = QHBoxLayout(self.ctx_frame)
        ctx_layout.setContentsMargins(6, 4, 6, 4)

        self.ctx_label = QLabel("", self.ctx_frame)
        self.ctx_label.setStyleSheet("color: #a1a1aa; font-size: 11px;")
        self.ctx_label.setWordWrap(True)

        clear_ctx_btn = QPushButton("✕ Clear Context", self.ctx_frame)
        clear_ctx_btn.setFixedHeight(20)
        clear_ctx_btn.setStyleSheet("QPushButton { color: #f87171; background: none; border: 1px solid #451a1a; border-radius: 4px; padding: 1px 6px; font-size: 10px; } QPushButton:hover { background-color: #7f1d1d; color: #ffffff; }")
        clear_ctx_btn.clicked.connect(self.clear_context)

        ctx_layout.addWidget(self.ctx_label, 1)
        ctx_layout.addWidget(clear_ctx_btn)
        self.ctx_frame.hide()
        card_layout.addWidget(self.ctx_frame)

        # ── Action Buttons Row ──
        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(4)

        # Features row (including the requested Feather feature & grammar/pro enhancements)
        action_buttons = [
            ("✍️ Rewrite", "rewrite_short"),
            ("🪶 Feather", "feather"),
            ("🔤 Grammar", "grammar"),
            ("✨ Improve", "improve"),
            ("💼 Pro", "professional"),
            ("📋 Plan", "plan"),
            ("📖 Explain", "explain"),
            ("🌐 Translate", "translate"),
            ("📝 Summarize", "summarize"),
            ("📑 Bullets", "bullet_points"),
            ("💬 Answer", "answer_mode"),
            ("⚖️ Diff", "compare_diff")
        ]

        for label, act in action_buttons:
            btn = QPushButton(label, self.card)
            btn.setFixedHeight(26)
            btn.setToolTip(label)
            btn.setStyleSheet("""
                QPushButton { background-color: #272730; color: #e4e4e7; border: 1px solid #3f3f4e; border-radius: 5px; padding: 2px 7px; font-size: 10px; font-weight: 600; }
                QPushButton:hover { background-color: #4338ca; color: #ffffff; border-color: #6366f1; }
            """)
            btn.clicked.connect(lambda checked, a=act: self.execute_action(a))
            btn_layout.addWidget(btn)

        self.lang_combo = QComboBox(self.card)
        self.lang_combo.setToolTip("Target Language for Translation")
        self.lang_combo.addItems(["Tamil", "English", "Tanglish", "Hindi", "Malayalam", "Telugu", "French", "German", "Spanish", "Japanese"])
        self.lang_combo.setStyleSheet("""
            QComboBox { background-color: #272730; color: #60a5fa; border: 1px solid #3f3f4e; border-radius: 5px; padding: 2px 6px; font-size: 10px; font-weight: bold; }
            QComboBox::drop-down { border: none; }
            QComboBox QAbstractItemView { background-color: #1e1e24; color: #e4e4e7; }
        """)
        btn_layout.addWidget(self.lang_combo)

        card_layout.addLayout(btn_layout)

        # ── Media & Readability Row ──
        media_row = QHBoxLayout()
        media_row.setSpacing(6)

        self.voice_btn = QPushButton("🎙 Voice", self.card)
        self.voice_btn.setFixedHeight(24)
        self.voice_btn.setCheckable(True)
        self.voice_btn.setStyleSheet("QPushButton { background-color: #272730; color: #e4e4e7; border-radius: 5px; padding: 2px 8px; font-size: 11px; } QPushButton:hover { background-color: #3f3f4e; }")
        self.voice_btn.clicked.connect(self.toggle_voice_input)

        tts_btn = QPushButton("🔊 Read Aloud", self.card)
        tts_btn.setFixedHeight(24)
        tts_btn.setStyleSheet("QPushButton { background-color: #272730; color: #e4e4e7; border-radius: 5px; padding: 2px 8px; font-size: 11px; } QPushButton:hover { background-color: #3f3f4e; }")
        tts_btn.clicked.connect(self.read_aloud)

        img_btn = QPushButton("🖼 Image", self.card)
        img_btn.setFixedHeight(24)
        img_btn.setStyleSheet("QPushButton { background-color: #272730; color: #e4e4e7; border-radius: 5px; padding: 2px 8px; font-size: 11px; } QPushButton:hover { background-color: #3f3f4e; }")
        img_btn.clicked.connect(self.generate_image)

        zoom_out_btn = QPushButton("A-", self.card)
        zoom_out_btn.setFixedSize(24, 24)
        zoom_out_btn.setToolTip("Decrease output font size")
        zoom_out_btn.setStyleSheet("QPushButton { background-color: #272730; color: #a1a1aa; border-radius: 4px; font-weight: bold; }")
        zoom_out_btn.clicked.connect(self._zoom_out)

        zoom_in_btn = QPushButton("A+", self.card)
        zoom_in_btn.setFixedSize(24, 24)
        zoom_in_btn.setToolTip("Increase output font size")
        zoom_in_btn.setStyleSheet("QPushButton { background-color: #272730; color: #a1a1aa; border-radius: 4px; font-weight: bold; }")
        zoom_in_btn.clicked.connect(self._zoom_in)

        self.stats_label = QLabel("Words: 0 | Chars: 0", self.card)
        self.stats_label.setStyleSheet("color: #71717a; font-size: 10px;")

        media_row.addWidget(self.voice_btn)
        media_row.addWidget(tts_btn)
        media_row.addWidget(img_btn)
        media_row.addStretch()
        media_row.addWidget(self.stats_label)
        media_row.addWidget(zoom_out_btn)
        media_row.addWidget(zoom_in_btn)
        card_layout.addLayout(media_row)

        # ── Output View ──
        self.output_view = QTextEdit(self.card)
        self.output_view.setReadOnly(True)
        self._update_output_font()
        self.output_view.setStyleSheet("""
            QTextEdit { background-color: #141418; color: #e4e4e7; border: 1px solid #272730; border-radius: 6px; padding: 8px; line-height: 1.5; }
        """)
        self.output_view.textChanged.connect(self._update_stats)
        card_layout.addWidget(self.output_view, 1)

        # ── Output Actions Toolbar ──
        out_bar = QHBoxLayout()
        out_bar.setSpacing(6)

        self.status_label = QLabel("Ready", self.card)
        self.status_label.setStyleSheet("color: #a1a1aa; font-size: 11px;")

        copy_btn = QPushButton("📋 Copy", self.card)
        copy_btn.setFixedHeight(24)
        copy_btn.setStyleSheet("QPushButton { background-color: #272730; color: #e4e4e7; border-radius: 5px; padding: 2px 10px; font-size: 11px; } QPushButton:hover { background-color: #3f3f4e; }")
        copy_btn.clicked.connect(self._copy_output)

        paste_app_btn = QPushButton("📥 Paste to App", self.card)
        paste_app_btn.setFixedHeight(24)
        paste_app_btn.setToolTip("Insert AI response directly into your previous active app")
        paste_app_btn.setStyleSheet("QPushButton { background-color: #4f46e5; color: #ffffff; border-radius: 5px; padding: 2px 10px; font-size: 11px; font-weight: bold; } QPushButton:hover { background-color: #6366f1; }")
        paste_app_btn.clicked.connect(self._paste_output_to_app)

        retry_btn = QPushButton("🔄 Retry", self.card)
        retry_btn.setFixedHeight(24)
        retry_btn.setToolTip("Regenerate response with current model")
        retry_btn.setStyleSheet("QPushButton { background-color: #272730; color: #fbbf24; border-radius: 5px; padding: 2px 8px; font-size: 11px; } QPushButton:hover { background-color: #3f3f4e; }")
        retry_btn.clicked.connect(self.retry_last_action)

        clear_btn = QPushButton("✂️ Clear", self.card)
        clear_btn.setFixedHeight(24)
        clear_btn.setStyleSheet("QPushButton { background-color: #272730; color: #f87171; border-radius: 5px; padding: 2px 8px; font-size: 11px; } QPushButton:hover { background-color: #3f3f4e; }")
        clear_btn.clicked.connect(self._clear_all)

        out_bar.addWidget(self.status_label, 1)
        out_bar.addWidget(retry_btn)
        out_bar.addWidget(copy_btn)
        out_bar.addWidget(paste_app_btn)
        out_bar.addWidget(clear_btn)
        card_layout.addLayout(out_bar)

        # ── Input Row with Autocomplete & Controls ──
        bottom_row = QHBoxLayout()
        bottom_row.setSpacing(6)

        self.input_field = HistoryLineEdit(self.history_manager, self.card)
        self.input_field.setPlaceholderText("Type a prompt or press Enter... (Up/Down for history, / for commands)")
        self.input_field.setStyleSheet("""
            QLineEdit { background-color: #141418; color: #f4f4f5; border: 1px solid #272730; border-radius: 6px; padding: 6px 10px; font-size: 12px; }
            QLineEdit:focus { border: 1px solid #6366f1; }
        """)
        self.input_field.returnPressed.connect(self.on_submit_prompt)

        self.stop_btn = QPushButton("⏹ Stop", self.card)
        self.stop_btn.setFixedHeight(28)
        self.stop_btn.setStyleSheet("QPushButton { background-color: #272730; color: #fca5a5; border-radius: 6px; padding: 2px 10px; font-weight: bold; } QPushButton:hover { background-color: #7f1d1d; color: #ffffff; }")
        self.stop_btn.clicked.connect(self.stop_generation)

        self.send_btn = QPushButton("Send 🚀", self.card)
        self.send_btn.setFixedHeight(28)
        self.send_btn.setStyleSheet("QPushButton { background-color: #4f46e5; color: #ffffff; border-radius: 6px; padding: 2px 12px; font-weight: bold; } QPushButton:hover { background-color: #6366f1; }")
        self.send_btn.clicked.connect(self.on_submit_prompt)

        bottom_row.addWidget(self.input_field, 1)
        bottom_row.addWidget(self.stop_btn)
        bottom_row.addWidget(self.send_btn)
        card_layout.addLayout(bottom_row)

        # ── Live Writing Assistant Frame (Debounced) ──
        self.writing_suggest_frame = QFrame(self.card)
        self.writing_suggest_frame.setStyleSheet("QFrame { background-color: #1a1a2e; border: 1px solid #4338ca; border-radius: 6px; padding: 4px; }")
        self.writing_suggest_frame.hide()

        ws_layout = QHBoxLayout(self.writing_suggest_frame)
        ws_layout.setContentsMargins(6, 4, 6, 4)
        ws_layout.setSpacing(6)

        self.writing_suggest_label = QLabel("", self.writing_suggest_frame)
        self.writing_suggest_label.setWordWrap(True)
        self.writing_suggest_label.setStyleSheet("color: #a5b4fc; font-size: 11px; border: none;")
        self.writing_suggest_label.setTextInteractionFlags(Qt.TextSelectableByMouse)

        self.writing_apply_btn = QPushButton("✔ Apply", self.writing_suggest_frame)
        self.writing_apply_btn.setFixedHeight(22)
        self.writing_apply_btn.setStyleSheet("QPushButton { background-color: #4f46e5; color: #ffffff; border-radius: 5px; padding: 2px 8px; font-size: 10px; font-weight: bold; } QPushButton:hover { background-color: #6366f1; }")
        self.writing_apply_btn.clicked.connect(self._apply_writing_suggestion)

        self.writing_copy_btn = QPushButton("📋", self.writing_suggest_frame)
        self.writing_copy_btn.setFixedSize(26, 22)
        self.writing_copy_btn.setStyleSheet("QPushButton { background-color: #272730; color: #e4e4e7; border-radius: 5px; font-size: 11px; } QPushButton:hover { background-color: #3f3f4e; }")
        self.writing_copy_btn.clicked.connect(self._copy_writing_suggestion)

        self.writing_dismiss_btn = QPushButton("✕", self.writing_suggest_frame)
        self.writing_dismiss_btn.setFixedSize(22, 22)
        self.writing_dismiss_btn.setStyleSheet("QPushButton { color: #a1a1aa; background: none; border: none; font-size: 11px; } QPushButton:hover { color: #ef4444; }")
        self.writing_dismiss_btn.clicked.connect(self.writing_suggest_frame.hide)

        ws_layout.addWidget(self.writing_suggest_label, 1)
        ws_layout.addWidget(self.writing_apply_btn)
        ws_layout.addWidget(self.writing_copy_btn)
        ws_layout.addWidget(self.writing_dismiss_btn)
        card_layout.addWidget(self.writing_suggest_frame)

        self._writing_timer = QTimer(self)
        self._writing_timer.setSingleShot(True)
        self._writing_timer.setInterval(650)
        self._writing_timer.timeout.connect(self._request_writing_suggestion)
        self._writing_worker = None
        self._writing_think_filter = ThinkFilter()
        self._writing_last_text = ""

        main_layout.addWidget(self.card)

        # Autocompletion words
        self.completer_words = [
            "/rewrite - Rewrite and polish text",
            "/feather - Lighten and soften tone with breezy phrasing",
            "/grammar - Fix spelling and grammar strictly",
            "/improve - Enhance clarity and elegance",
            "/pro - Executive corporate polish",
            "/plan - Step-by-step actionable breakdown",
            "/explain - Explain concept clearly",
            "/translate - Translate to target language",
            "/summarize - Key bullet points summary",
            "/bullets - Convert notes to organized bullets",
            "/code - Debug and explain code",
            "/json - Return valid JSON only",
            "/tanglish - Answer strictly in Tanglish",
            "/direct - Direct answer without introduction",
        ]
        self.completer_model = QStringListModel(self.completer_words, self)
        self.completer = QCompleter(self.completer_model, self)
        self.completer.setCaseSensitivity(Qt.CaseInsensitive)
        self.completer.setCompletionMode(QCompleter.PopupCompletion)

        self.input_field.textChanged.connect(self._on_input_text_changed)

    def _toggle_pin(self):
        self._is_pinned = self.pin_btn.isChecked()
        if self._is_pinned:
            self.pin_btn.setText("📌 (Pinned)")
        else:
            self.pin_btn.setText("📌")

    def _zoom_in(self):
        if self._base_font_size < 20:
            self._base_font_size += 1
            self._update_output_font()

    def _zoom_out(self):
        if self._base_font_size > 9:
            self._base_font_size -= 1
            self._update_output_font()

    def _update_output_font(self):
        font = QFont("Segoe UI", self._base_font_size)
        self.output_view.setFont(font)

    def _update_stats(self):
        text = self.output_view.toPlainText()
        words = len(text.split()) if text.strip() else 0
        chars = len(text)
        self.stats_label.setText(f"Words: {words} | Chars: {chars}")

    def _on_input_text_changed(self, text: str):
        if text.startswith("/"):
            self.input_field.setCompleter(self.completer)
            self.writing_suggest_frame.hide()
            self._writing_timer.stop()
        else:
            self.input_field.setCompleter(None)
            active_skill = getattr(self.skill_manager, "active_skill_name", "")
            is_code_skill = "code" in active_skill.lower() or "json" in active_skill.lower()
            if is_code_skill or text.strip().startswith(("/plan", "/code", "/json")):
                self.writing_suggest_frame.hide()
                self._writing_timer.stop()
            else:
                clean_t = text.strip()
                if len(clean_t) >= 4 and not clean_t.isdigit() and any(c.isalpha() for c in clean_t):
                    self._writing_timer.start()
                else:
                    self.writing_suggest_frame.hide()
                    self._writing_timer.stop()

    def _request_writing_suggestion(self):
        text = self.input_field.text().strip()
        if not text or len(text) < 4 or text.startswith("/"):
            self.writing_suggest_frame.hide()
            return

        if text == getattr(self, "_writing_last_text", ""):
            return
        self._writing_last_text = text

        if self._writing_worker and self._writing_worker.isRunning():
            try:
                self._writing_worker.terminate()
                self._writing_worker.wait(200)
            except Exception:
                pass

        self.writing_suggest_label.setText("✍️ Checking…")
        self.writing_suggest_frame.show()
        self._writing_think_filter.reset()

        sys_prompt, prompt = self.ollama.get_action_prompt("writing_assist", text)

        def _gen():
            yield from self.ollama.stream_generate(prompt, system_prompt=sys_prompt)

        self._writing_worker = WorkerThread(_gen)
        self._writing_worker.chunk_received.connect(self._on_writing_chunk)
        self._writing_worker.finished.connect(self._on_writing_finished)
        self._writing_worker.start()

    def _on_writing_chunk(self, chunk: str):
        filtered = self._writing_think_filter.process_chunk(chunk)
        if filtered:
            cur = self.writing_suggest_label.text()
            if cur == "✍️ Checking…":
                self.writing_suggest_label.setText(filtered.strip())
            else:
                self.writing_suggest_label.setText((cur + filtered).strip())

    def _on_writing_finished(self):
        flushed = self._writing_think_filter.flush()
        if flushed:
            cur = self.writing_suggest_label.text()
            if cur == "✍️ Checking…":
                self.writing_suggest_label.setText(flushed.strip())
            else:
                self.writing_suggest_label.setText((cur + flushed).strip())

        cleaned = clean_think_text(self.writing_suggest_label.text())
        inp = self.input_field.text().strip()
        if not cleaned or cleaned.strip().lower() == inp.lower():
            self.writing_suggest_frame.hide()
            return
        if len(cleaned) > 180:
            cleaned = cleaned[:180].rsplit(" ", 1)[0] + "…"
        self.writing_suggest_label.setText(f"✨ {cleaned}")

    def _apply_writing_suggestion(self):
        sug = self.writing_suggest_label.text().lstrip("✨ ").strip()
        if sug and sug != "✍️ Checking…":
            self.input_field.setText(sug)
            self.writing_suggest_frame.hide()
            self.input_field.setFocus()

    def _copy_writing_suggestion(self):
        sug = self.writing_suggest_label.text().lstrip("✨ ").strip()
        if sug and sug != "✍️ Checking…":
            QApplication.clipboard().setText(sug)
            self.writing_copy_btn.setText("✓")
            QTimer.singleShot(1200, lambda: self.writing_copy_btn.setText("📋"))

    def open_rag_window(self):
        kb_win = getattr(self, "kb_window", None)
        if kb_win is not None:
            kb_win.open_window()
        else:
            QMessageBox.information(
                self, "Knowledge Base / RAG",
                "Knowledge Base window is not initialized. Restart the app from main.py."
            )

    def open_settings(self):
        dlg = SettingsDialog(self.config, self)
        if dlg.exec():
            self.ollama.configure_from_config(self.config)
            self._apply_theme(self.config.get("theme", "system"))
            self.refresh_model_dropdown()
            self.status_label.setText("✓ Settings saved")

    def show_quick_help(self):
        QuickHelpDialog(self).exec_()

    def show_history_dialog(self):
        dlg = HistoryDialog(self.history_manager, parent=self)
        dlg.exec_()

    def refresh_model_dropdown(self):
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        all_items = self.ollama.get_all_provider_models(include_live=False)
        active_model = self.ollama.get_model_name()
        active_provider = self.ollama.get_provider_name()
        if not all_items:
            all_items = [(active_provider, active_model)]
        selected_idx = -1
        for pname, mname in all_items:
            self.model_combo.addItem(f"{pname} / {mname}", (pname, mname))
            row = self.model_combo.count() - 1
            if mname == active_model and pname == active_provider:
                selected_idx = row
            elif selected_idx < 0 and mname == active_model:
                selected_idx = row
        if selected_idx >= 0:
            self.model_combo.setCurrentIndex(selected_idx)
        self.model_combo.blockSignals(False)

    def _on_model_changed(self, model_name: str):
        if not model_name:
            return
        data = self.model_combo.currentData()
        if isinstance(data, tuple) and len(data) == 2:
            provider, model = str(data[0]), str(data[1])
            self.ollama.set_model(model, provider=provider)
            self.status_label.setText(f"Model: {provider} / {model}")
        else:
            self.ollama.set_model(model_name)
            self.status_label.setText(f"Model: {model_name}")

    def refresh_skill_dropdown(self):
        self.skill_combo.blockSignals(True)
        self.skill_combo.clear()
        self.skill_combo.addItem("None (Default)")
        for name in self.skill_manager.get_skill_names():
            self.skill_combo.addItem(name)
        self.skill_combo.addItem("➕ Add Custom Skill...")

        active = self.skill_manager.active_skill_name
        idx = self.skill_combo.findText(active)
        if idx >= 0:
            self.skill_combo.setCurrentIndex(idx)
        else:
            self.skill_combo.setCurrentIndex(0)
        self.skill_combo.blockSignals(False)

    def _on_skill_selected(self, index: int):
        selected_text = self.skill_combo.itemText(index)
        if selected_text == "➕ Add Custom Skill...":
            dlg = AddSkillDialog(self)
            if dlg.exec():
                name, prompt = dlg.get_skill_data()
                if name and prompt:
                    self.skill_manager.add_skill(name, prompt)
                    self.skill_manager.set_active_skill(name)
                    self.refresh_skill_dropdown()
                    self.status_label.setText(f"Added skill: {name}")
                else:
                    self.refresh_skill_dropdown()
            else:
                self.refresh_skill_dropdown()
        else:
            self.skill_manager.set_active_skill(selected_text)
            self.status_label.setText(f"Skill: {selected_text}")

    def _detect_clipboard(self):
        try:
            cb_text = QApplication.clipboard().text()
            if cb_text and cb_text.strip():
                self.selected_text = cb_text.strip()
        except Exception:
            pass

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.LeftButton:
            self._drag_active = True
            self._drag_start_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent):
        if self._drag_active and self._drag_start_pos is not None:
            self.move(event.globalPosition().toPoint() - self._drag_start_pos)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent):
        if event.button() == Qt.LeftButton:
            self._drag_active = False
            self._drag_start_pos = None
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            if not self._is_pinned:
                self.hide()
        super().keyPressEvent(event)

    def show_centered(self):
        try:
            self._last_active_hwnd = int(ctypes.windll.user32.GetForegroundWindow() or 0)
        except Exception:
            self._last_active_hwnd = None

        screen = QApplication.primaryScreen().geometry()
        x = (screen.width() - self.width()) // 2
        y = (screen.height() - self.height()) // 3
        self.move(x, y)
        self.setWindowState((self.windowState() & ~Qt.WindowMinimized) | Qt.WindowActive)
        self.show()
        self.raise_()
        self.activateWindow()
        self.input_field.setFocus()

    def show_near_cursor(self):
        try:
            self._last_active_hwnd = int(ctypes.windll.user32.GetForegroundWindow() or 0)
        except Exception:
            self._last_active_hwnd = None

        try:
            cursor_pos = QCursor.pos()
            screen = QGuiApplication.screenAt(cursor_pos) or QApplication.primaryScreen()
            geo = screen.availableGeometry()
            w, h = self.width(), self.height()
            x = min(cursor_pos.x() + 15, geo.right() - w - 15)
            y = min(cursor_pos.y() + 15, geo.bottom() - h - 15)
            x = max(geo.left() + 15, x)
            y = max(geo.top() + 15, y)
            self.move(x, y)
        except Exception:
            self.show_centered()

        self.setWindowState((self.windowState() & ~Qt.WindowMinimized) | Qt.WindowActive)
        self.show()
        self.raise_()
        self.activateWindow()
        self.input_field.setFocus()

    def show_with_context(self, context_text: str):
        self.selected_text = context_text.strip()
        words = len(self.selected_text.split())
        chars = len(self.selected_text)
        preview = self.selected_text.replace("\n", " ")
        if len(preview) > 180:
            preview = preview[:180] + "…"
        self.ctx_label.setText(f"📋 Context ({words} words, {chars} chars):\n\"{preview}\"")
        self.ctx_frame.show()

    def clear_context(self):
        self.selected_text = ""
        self.ctx_label.setText("")
        self.ctx_frame.hide()

    def on_submit_prompt(self):
        prompt = self.input_field.text().strip()
        if not prompt:
            return

        # Check for slash commands
        if prompt.startswith("/"):
            parts = prompt.split(" ", 1)
            cmd = parts[0].lower()
            remaining = parts[1] if len(parts) > 1 else self.selected_text
            cmd_action_map = {
                "/rewrite": "rewrite_short",
                "/feather": "feather",
                "/grammar": "grammar",
                "/improve": "improve",
                "/pro": "professional",
                "/plan": "plan",
                "/explain": "explain",
                "/translate": "translate",
                "/summarize": "summarize",
                "/bullets": "bullet_points",
                "/code": "code_fix",
                "/direct": "answer_mode",
                "/answer": "answer_mode"
            }
            if cmd in cmd_action_map:
                if remaining:
                    self.selected_text = remaining
                self.execute_action(cmd_action_map[cmd])
                return

        self._current_action_name = "prompt"
        self._current_user_input = prompt

        combined_prompt = prompt
        if self.selected_text:
            combined_prompt = f"Context:\n{self.selected_text}\n\nTask/Question:\n{prompt}"

        self._run_action(combined_prompt)

    def execute_action(self, action_type: str):
        if action_type == "quick_help":
            self.show_quick_help()
            return

        target_text = self.selected_text or self.input_field.text().strip()
        if not target_text:
            cb_text = QApplication.clipboard().text()
            if cb_text and cb_text.strip():
                target_text = cb_text.strip()
                self.selected_text = target_text
                self.show_with_context(target_text)

        if not target_text:
            self.output_view.setPlainText("Please select text, copy text to clipboard, or enter a prompt below.")
            return

        self._current_action_name = action_type
        self._current_user_input = target_text
        target_lang = self.lang_combo.currentText()

        sys_prompt, prompt_text = self.ollama.get_action_prompt(action_type, target_text, target_lang=target_lang)
        self._run_action(prompt_text, system_prompt=sys_prompt)

    def retry_last_action(self):
        """Re-runs the previous prompt or action with the current settings."""
        if self._current_user_input:
            self.execute_action(self._current_action_name)
        else:
            self.on_submit_prompt()

    def _run_action(self, user_input: str, system_prompt: str = ""):
        if self.worker and self.worker.isRunning():
            try:
                self.worker.cancel()
                self.worker.wait(400)
            except Exception:
                pass

        self.output_view.clear()
        self.think_filter.reset()

        model_name = self.ollama.get_model_for_action(self._current_action_name)
        self.status_label.setText(f"⏳ Generating via {model_name}…")

        # Save started entry in history
        self._last_entry_id = self.history_manager.add_started_entry(
            self._current_action_name,
            self._current_user_input or user_input,
            model=model_name
        )

        skill_directive = self.skill_manager.get_active_skill_prompt()
        if skill_directive:
            combined_sys = f"{skill_directive}\n\n{system_prompt}".strip()
        else:
            combined_sys = system_prompt.strip()

        temp = self.ollama._get_temperature_for_prompt(combined_sys)

        def _generate():
            if self._current_action_name == "compare_diff":
                yield self.ollama.generate_diff(user_input, combined_sys, temperature=temp)
            else:
                yield from self.ollama.stream_generate(user_input, system_prompt=combined_sys, model=model_name, temperature=temp)

        self.worker = WorkerThread(_generate)
        self.worker.chunk_received.connect(self._append_chunk)
        self.worker.finished.connect(self._on_worker_finished)
        self.worker.start()

    def _append_chunk(self, chunk: str):
        filtered = self.think_filter.process_chunk(chunk)
        if filtered:
            self.output_view.insertPlainText(filtered)
            sb = self.output_view.verticalScrollBar()
            sb.setValue(sb.maximum())

    def _on_worker_finished(self):
        flushed = self.think_filter.flush()
        if flushed:
            self.output_view.insertPlainText(flushed)

        full_text = self.output_view.toPlainText()
        cleaned = clean_think_text(full_text)
        if cleaned != full_text:
            self.output_view.setPlainText(cleaned)

        if cleaned:
            self.history_manager.add_entry(
                self._current_action_name,
                self._current_user_input or "Prompt",
                cleaned,
                model=self.ollama.get_model_name(),
                entry_id=self._last_entry_id
            )

        self.status_label.setText("✓ Ready")

    def _on_thinking_state_changed(self, is_thinking: bool):
        model_name = self.ollama.get_model_name()
        if is_thinking:
            self.status_label.setText(f"💭 Thinking via {model_name}…")
        else:
            self.status_label.setText(f"⚡ Generating response via {model_name}…")

    def stop_generation(self):
        if getattr(self, "worker", None) and self.worker.isRunning():
            try:
                self.worker.cancel()
            except Exception:
                pass
        self.status_label.setText("⏹ Stopped")

    def toggle_voice_input(self):
        if not hasattr(self.audio, "start_recording"):
            return
        if self.voice_btn.isChecked():
            # Stop recording and transcribe
            self.voice_btn.setChecked(False)
            self.voice_btn.setText("⏳ Transcribing…")
            text = self.audio.stop_and_transcribe()

            def _reset_btn():
                self.voice_btn.setText("🎙 Voice")

            QTimer.singleShot(1500, _reset_btn)
            if text and text.strip():
                self.input_field.setText(text.strip())
                self.on_submit_prompt()
            else:
                self.status_label.setText("No speech detected. Try again.")
        else:
            # Start recording
            self.voice_btn.setChecked(True)
            self.voice_btn.setText("🔴 Recording…")
            self.audio.start_recording()

    def read_aloud(self):
        content = self.output_view.toPlainText().strip()
        if content:
            self.audio.speak(content)

    def generate_image(self):
        prompt = self.input_field.text().strip() or self.selected_text or "A cinematic scenic mountain landscape"
        self.status_label.setText("🖼 Generating image via Stable Diffusion…")
        result_path = self.image.generate_image(prompt)

        def _show_result():
            if result_path and os.path.exists(result_path):
                self.output_view.setPlainText(f"✅ Image successfully generated and saved to:\n{result_path}")
                self.status_label.setText("🖼 Image Ready")
            else:
                self.status_label.setText("⚠️ Image generation service not reachable.")

        QTimer.singleShot(250, _show_result)

    def _copy_output(self):
        content = self.output_view.toPlainText().strip()
        if content:
            QApplication.clipboard().setText(content)
            self.status_label.setText("✓ Copied to clipboard")
        else:
            self.status_label.setText("Nothing to copy")

    def _paste_output_to_app(self):
        content = self.output_view.toPlainText().strip()
        if not content:
            self.status_label.setText("Nothing to paste")
            return
        target_hwnd = self._last_active_hwnd
        self.hide()
        paste_text_to_window(target_hwnd, content)

    def _clear_all(self):
        self.output_view.clear()
        self.input_field.clear()
        self.clear_context()
        self.status_label.setText("Output cleared")

    def process_clipboard_selection(self, text: str = ""):
        if not text:
            text = self.selected_text or QApplication.clipboard().text()
        if not text.strip():
            self.show_near_cursor()
            self.output_view.setPlainText("No selected text detected. Please highlight text or copy to clipboard.")
            return

        self.selected_text = text.strip()
        self.show_with_context(self.selected_text)
        self.show_near_cursor()
        target_lang = self.lang_combo.currentText()
        sys_prompt, prompt = self.ollama.get_action_prompt("rewrite_short", text[:300], target_lang=target_lang)
        self._run_action(prompt, system_prompt=sys_prompt)

    def closeEvent(self, event):
        if hasattr(self.audio, "stop_recording"):
            try:
                self.audio.stop_recording()
            except Exception:
                pass
        event.accept()


# Compatibility aliases for existing imports
AIHelperWindowClass = AIHelperWindow
NearbySuggestionPopupClass = NearbySuggestionPopup
HistoryManagerClass = HistoryManager
