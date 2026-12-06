#!/usr/bin/env python3
"""
Random Clip Player - A polished video clip player with random playback
Version 4.5 - Bugfix & Stability
"""

import sys
import os
import locale
import json
import random
import ctypes
import shutil
import subprocess
import tempfile
import threading
import argparse
import logging
import traceback

# libmpv requires LC_NUMERIC to be "C" — set this before importing mpv
locale.setlocale(locale.LC_NUMERIC, "C")
from enum import Enum
from pathlib import Path
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, 
    QPushButton, QSlider, QLabel, QFrame, QSizePolicy,
    QFileDialog, QMessageBox, QDialog, QListWidget, QListWidgetItem,
    QScrollArea, QCheckBox, QComboBox, QProgressDialog, QTextBrowser,
    QDialogButtonBox
)
from PySide6.QtCore import Qt, QTimer, QMimeData, QPoint, QPropertyAnimation, QEasingCurve, Signal, QObject, QEvent
from PySide6.QtGui import QFont, QKeySequence, QIcon, QDrag, QPixmap, QPainter, QShortcut, QAction, QActionGroup

# Medal.tv collections (Windows only; optional)
try:
    import medal_collections
    MEDAL_AVAILABLE = sys.platform == "win32"
except ImportError:
    medal_collections = None  # type: ignore[assignment]
    MEDAL_AVAILABLE = False

# Session (Watch Together) support — imported lazily to keep solo mode clean
try:
    from session_client import SessionClient
    SESSION_AVAILABLE = True
except ImportError:
    SessionClient = None  # type: ignore[assignment,misc]
    SESSION_AVAILABLE = False

try:
    from p2p_panel import P2PController, P2PPanel
    P2P_AVAILABLE = True
except ImportError as _p2p_err:  # aiortc missing
    P2P_AVAILABLE = False
    P2P_IMPORT_ERROR = str(_p2p_err)

# Help python-mpv find libmpv on each platform
if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS'):
    # PyInstaller one-file build: extracted files are in _MEIPASS
    base_dir = sys._MEIPASS
elif "__compiled__" in globals():
    # Nuitka
    base_dir = os.path.dirname(sys.executable)
else:
    base_dir = os.path.dirname(os.path.abspath(__file__))

if sys.platform == "win32":
    # Windows: bundled mpv-1.dll in lib/
    os.environ["PATH"] = os.path.join(base_dir, "lib") + os.pathsep + os.environ.get("PATH", "")
elif sys.platform == "darwin":
    # macOS: DYLD_LIBRARY_PATH is stripped by SIP.
    # python-mpv uses ctypes.util.find_library('mpv') at import time, which returns None
    # when libmpv is not installed system-wide. Patch find_library to return our bundled path.
    import ctypes.util as _ctypes_util
    _mpv_candidates = [
        os.path.join(base_dir, "lib", "libmpv.dylib"),
        "/opt/homebrew/lib/libmpv.dylib",
        "/usr/local/lib/libmpv.dylib",
    ]
    _bundled_mpv_path = next((p for p in _mpv_candidates if os.path.isfile(p)), None)
    if _bundled_mpv_path:
        _orig_find_library = _ctypes_util.find_library
        def _patched_find_library(name):
            if name == 'mpv':
                return _bundled_mpv_path
            return _orig_find_library(name)
        _ctypes_util.find_library = _patched_find_library

import mpv

# ============================================================================
# Session Phase Enum
# ============================================================================

class SessionPhase(Enum):
    """Workflow phase for the current clip-change in a Watch Together session."""
    IDLE = "idle"                # Nothing happening / normal playback
    UPLOADING = "uploading"      # Uploading a clip to the session
    DOWNLOADING = "downloading"  # Downloading a clip (prepare_video)
    READY_WAIT = "ready_wait"    # Video loaded, waiting for all_ready
    SYNCING = "syncing"          # Join-in-progress: waiting for sync video

# ============================================================================
# MPV Player Signals (thread-safe communication from MPV to UI)
# ============================================================================

class PlayerSignals(QObject):
    """
    Signals used to route MPV property observers (which run on a background thread)
    safely back to the Qt main thread to update the GUI without crashing.
    """
    time_updated = Signal(float)
    duration_changed = Signal(float)
    eof_reached = Signal()
    playback_state_changed = Signal(bool) # True = playing, False = paused
    medal_collections_loaded = Signal(object)  # list[medal_collections.MedalCollection]

# ============================================================================
# Constants
# ============================================================================

VERSION = "5.0.0"
GITHUB_REPO = "Ukunda/RDM"

VIDEO_EXTENSIONS = {
    '.mp4', '.avi', '.mkv', '.mov', '.wmv', '.flv', 
    '.webm', '.m4v', '.mpeg', '.mpg', '.3gp', '.ts', '.mts'
}

# Modern Dark Color Palette
COLORS = {
    'bg_dark': '#0d1117',
    'bg_medium': '#161b22',
    'bg_light': '#21262d',
    'accent_green': '#238636',
    'accent_green_hover': '#2ea043',
    'accent_orange': '#d29922',
    'accent_orange_hover': '#e3b341',
    'accent_blue': '#388bfd',
    'accent_blue_hover': '#58a6ff',
    'accent_red': '#f85149',
    'text_primary': '#f0f6fc',
    'text_secondary': '#8b949e',
    'text_muted': '#484f58',
    'border': '#30363d',
}

# ============================================================================
# Configuration Management
# ============================================================================

class ConfigManager:
    """Handles loading and saving of application settings"""
    
    def __init__(self):
        if sys.platform == 'win32':
            appdata = os.environ.get('APPDATA', '')
            self.config_dir = Path(appdata) / "RandomClipPlayer" if appdata else Path.home() / "RandomClipPlayer"
        elif sys.platform == 'darwin':
            self.config_dir = Path.home() / "Library" / "Application Support" / "RandomClipPlayer"
        else:
            xdg = os.environ.get('XDG_CONFIG_HOME', '')
            self.config_dir = Path(xdg) / "RandomClipPlayer" if xdg else Path.home() / ".config" / "RandomClipPlayer"
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.config_file = self.config_dir / "config.json"
        self.default_config = {
            "clips_folder": "",
            "volume": 80,
            "blocked_clips": [],
            "liked_clips": [],
            "autoplay": False,
            "favorites_only": False,
            "scan_subfolders": True,
            "medal_collection": "",  # Medal collection id to filter by ("" = all clips)
            "auto_hide_controls": False,
            "startup_mode": "ask",
            "show_advanced_info": False,
            "dislike_action": "blacklist",
            "skipped_version": "",
            "session": {
                "server_ip": "",
                "server_port": "8765",
                "server_key": "",
                "username": "",
                "last_room_code": "",
            },
            "target_folder": "",
            "keybinds": {
                "play_random": "Space",
                "play_pause": "P",
                "toggle_speed": "S",
                "skip_back": "Left",
                "skip_forward": "Right",
                "previous_clip": "Backspace",
                "volume_up": "Up",
                "volume_down": "Down",
                "mute": "M",
                "stop": "Escape",
                "reshuffle": "R",
                "block_clip": "Delete",
                "like_clip": "L",
                "open_explorer": "E",
                "toggle_autoplay": "A",
                "frame_forward": "Period",
                "frame_backward": "Comma",
                "move_to_folder": "T"
            }
        }
        self.config = self.load_config()
        self._save_timer = QTimer()
        self._save_timer.setSingleShot(True)
        self._save_timer.timeout.connect(self._do_save)

    def load_config(self):
        """Load config from JSON file or return defaults (deep-merged)"""
        if self.config_file.exists():
            try:
                with open(self.config_file, 'r') as f:
                    saved = json.load(f)
                return self._deep_merge(self.default_config, saved)
            except Exception:
                return self.default_config.copy()
        return self.default_config.copy()

    @staticmethod
    def _deep_merge(defaults: dict, overrides: dict) -> dict:
        """Recursively merge overrides into defaults so nested dicts keep new default keys."""
        merged = defaults.copy()
        for key, value in overrides.items():
            if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
                merged[key] = ConfigManager._deep_merge(merged[key], value)
            else:
                merged[key] = value
        return merged

    def save_config(self):
        """Debounce save requests"""
        self._save_timer.start(500)  # 500ms debounce

    def _do_save(self):
        """Actually save current config to JSON file"""
        try:
            with open(self.config_file, 'w') as f:
                json.dump(self.config, f, indent=4)
        except Exception as e:
            logging.getLogger("rdm").warning(f"Failed to save config: {e}")

    def get(self, key):
        return self.config.get(key)

    def set(self, key, value):
        self.config[key] = value
        self.save_config()

class BlockedListDialog(QDialog):
    """Dialog to manage blocked/disliked clips"""
    
    def __init__(self, blocked_clips, restore_map=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Manage Disliked Clips")
        self.setMinimumSize(550, 450)
        self.blocked_clips = sorted(list(blocked_clips))
        self.removed_clips = set()
        self.delete_all_requested = False
        self._restore_map = restore_map or {}
        
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        
        # Header with count
        header = QLabel(f"👎 {len(self.blocked_clips)} disliked clip{'s' if len(self.blocked_clips) != 1 else ''}")
        header.setStyleSheet(f"color: {COLORS['text_primary']}; font-size: 14px; font-weight: bold; border: none;")
        layout.addWidget(header)
        
        info = QLabel("Select clips to unblock, or permanently delete all disliked files.")
        info.setStyleSheet(f"color: {COLORS['text_muted']}; font-size: 11px; border: none;")
        info.setWordWrap(True)
        layout.addWidget(info)
        
        # List widget
        self.list_widget = QListWidget()
        self.list_widget.setSelectionMode(QListWidget.ExtendedSelection)
        self.list_widget.setToolTip("Double-click to reveal in Explorer")
        self.list_widget.itemDoubleClicked.connect(self._open_in_explorer)
        
        for clip in self.blocked_clips:
            filename = os.path.basename(clip)
            # Check if it's in trash
            in_trash = any(orig == clip for orig in self._restore_map.values())
            label = f"🗑 {filename}" if in_trash else f"🚫 {filename}"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, clip)
            item.setToolTip(clip)
            self.list_widget.addItem(item)
            
        layout.addWidget(self.list_widget)
        
        # Buttons row 1: unblock
        btn_layout1 = QHBoxLayout()
        btn_layout1.setSpacing(8)
        
        unblock_btn = QPushButton("✅  Unblock Selected")
        unblock_btn.clicked.connect(self.unblock_selected)
        unblock_btn.setStyleSheet(self._action_btn_style(COLORS['accent_green']))
        btn_layout1.addWidget(unblock_btn)
        
        select_all_btn = QPushButton("Select All")
        select_all_btn.clicked.connect(self.list_widget.selectAll)
        select_all_btn.setStyleSheet(self._action_btn_style(COLORS['bg_light']))
        btn_layout1.addWidget(select_all_btn)

        layout.addLayout(btn_layout1)

        # Separator
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {COLORS['border']};")
        layout.addWidget(sep)

        # Buttons row 2: destructive + close
        btn_layout2 = QHBoxLayout()
        btn_layout2.setSpacing(8)
        
        delete_all_btn = QPushButton("🗑  Permanently Delete All Disliked")
        delete_all_btn.setStyleSheet(self._action_btn_style(COLORS['accent_red']))
        delete_all_btn.clicked.connect(self._on_delete_all)
        btn_layout2.addWidget(delete_all_btn)

        btn_layout2.addStretch()
        
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        close_btn.setStyleSheet(self._action_btn_style(COLORS['bg_light']))
        btn_layout2.addWidget(close_btn)
        
        layout.addLayout(btn_layout2)
        
        self.apply_styles()

    def _action_btn_style(self, bg_color):
        return f"""
            QPushButton {{
                background-color: {bg_color};
                color: {COLORS['text_primary']};
                border: none;
                border-radius: 4px;
                padding: 7px 14px;
                font-size: 11px;
            }}
            QPushButton:hover {{ opacity: 0.85; }}
        """

    def _on_delete_all(self):
        if not self.blocked_clips:
            return
        count = len(self.blocked_clips)
        reply = QMessageBox.warning(
            self, "Delete All Disliked",
            f"This will permanently delete {count} disliked file{'s' if count != 1 else ''} from disk.\n\n"
            "This cannot be undone!\n\nContinue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.delete_all_requested = True
            self.accept()
            
    def unblock_selected(self):
        selected_items = self.list_widget.selectedItems()
        for item in selected_items:
            clip_path = item.data(Qt.ItemDataRole.UserRole)
            self.removed_clips.add(clip_path)
            self.list_widget.takeItem(self.list_widget.row(item))
        # Update header
        remaining = self.list_widget.count()
        header = self.findChild(QLabel)
        if header:
            header.setText(f"👎 {remaining} disliked clip{'s' if remaining != 1 else ''}")
            
    def get_removed_clips(self):
        return self.removed_clips

    def _open_in_explorer(self, item):
        """Open the file's location in Explorer on double-click."""
        clip_path = item.data(Qt.ItemDataRole.UserRole)
        # If the original file exists, reveal it
        if os.path.exists(clip_path):
            target = clip_path
        else:
            # Check if it was trashed
            target = None
            for key, original in self._restore_map.items():
                if original == clip_path:
                    clips_dir = os.path.dirname(clip_path)
                    trash_path = os.path.join(clips_dir, ".trash", key)
                    if os.path.exists(trash_path):
                        target = trash_path
                    break
        if target:
            try:
                if sys.platform == 'win32':
                    import ctypes
                    ctypes.windll.shell32.ShellExecuteW(
                        None, "open", "explorer.exe", f'/select,"{target}"', None, 1
                    )
                elif sys.platform == 'darwin':
                    subprocess.Popen(['open', '-R', target])
                else:
                    subprocess.Popen(['xdg-open', os.path.dirname(target)])
            except Exception:
                pass

    def apply_styles(self):
        self.setStyleSheet(f"""
            QDialog {{
                background-color: {COLORS['bg_dark']};
                color: {COLORS['text_primary']};
            }}
            QListWidget {{
                background-color: {COLORS['bg_medium']};
                border: 1px solid {COLORS['border']};
                border-radius: 4px;
                color: {COLORS['text_primary']};
                padding: 4px;
            }}
            QListWidget::item {{
                padding: 4px;
            }}
            QListWidget::item:selected {{
                background-color: {COLORS['accent_blue']};
                color: {COLORS['text_primary']};
            }}
            QPushButton {{
                background-color: {COLORS['bg_light']};
                color: {COLORS['text_primary']};
                border: 1px solid {COLORS['border']};
                border-radius: 4px;
                padding: 6px 12px;
            }}
            QPushButton:hover {{
                background-color: {COLORS['bg_medium']};
                border-color: {COLORS['text_muted']};
            }}
            QLabel {{
                color: {COLORS['text_primary']};
            }}
        """)


class KeybindButton(QPushButton):
    """Button that captures key presses for keybind assignment"""
    
    def __init__(self, key_name, action_id, settings_dialog, parent=None):
        super().__init__(key_name, parent)
        self.key_name = key_name
        self.action_id = action_id
        self.settings_dialog = settings_dialog
        self.capturing = False
        
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.capturing = True
            self.setText("Press a key...")
            self.setStyleSheet(f"background-color: {COLORS['accent_blue']}; color: white; padding: 4px 8px; border-radius: 4px;")
        super().mousePressEvent(event)
        
    def keyPressEvent(self, event):
        if self.capturing:
            key = event.key()
            # Map Qt key to readable name
            key_map = {
                Qt.Key.Key_Space: "Space", Qt.Key.Key_Return: "Return", Qt.Key.Key_Escape: "Escape",
                Qt.Key.Key_Backspace: "Backspace", Qt.Key.Key_Delete: "Delete", Qt.Key.Key_Tab: "Tab",
                Qt.Key.Key_Left: "Left", Qt.Key.Key_Right: "Right", Qt.Key.Key_Up: "Up", Qt.Key.Key_Down: "Down",
                Qt.Key.Key_Period: "Period", Qt.Key.Key_Comma: "Comma",
                Qt.Key.Key_Home: "Home", Qt.Key.Key_End: "End", Qt.Key.Key_PageUp: "PageUp", Qt.Key.Key_PageDown: "PageDown",
            }
            
            new_key = None
            if key in key_map:
                new_key = key_map[key]
            elif Qt.Key.Key_A <= key <= Qt.Key.Key_Z:
                new_key = chr(key)
            elif Qt.Key.Key_0 <= key <= Qt.Key.Key_9:
                new_key = chr(key)
            elif Qt.Key.Key_F1 <= key <= Qt.Key.Key_F12:
                new_key = f"F{key - Qt.Key.Key_F1 + 1}"
            else:
                new_key = QKeySequence(key).toString()
            
            if new_key:
                # Check for conflicts and swap if needed
                old_key = self.key_name
                self.settings_dialog.handle_keybind_change(self.action_id, new_key, old_key)
                
            self.capturing = False
            self.setStyleSheet(f"background-color: {COLORS['bg_light']}; color: {COLORS['text_primary']}; padding: 4px 8px; border-radius: 4px; border: 1px solid {COLORS['border']};")
        else:
            super().keyPressEvent(event)
            
    def focusOutEvent(self, event):
        if self.capturing:
            self.capturing = False
            self.setText(self.key_name)
            self.setStyleSheet(f"background-color: {COLORS['bg_light']}; color: {COLORS['text_primary']}; padding: 4px 8px; border-radius: 4px; border: 1px solid {COLORS['border']};")
        super().focusOutEvent(event)


class SettingsDialog(QDialog):
    """Settings dialog with keybind configuration"""
    
    KEYBIND_LABELS = {
        "play_random": "Play Random Clip",
        "play_pause": "Play / Pause",
        "toggle_speed": "Toggle Speed",
        "skip_back": "Skip Back 10s",
        "skip_forward": "Skip Forward 10s",
        "previous_clip": "Previous Clip",
        "volume_up": "Volume Up",
        "volume_down": "Volume Down",
        "mute": "Mute",
        "stop": "Stop",
        "reshuffle": "Reshuffle Queue",
        "block_clip": "Block Clip",
        "like_clip": "Like Clip",
        "open_explorer": "Open in Explorer",
        "toggle_autoplay": "Toggle Autoplay",
        "frame_forward": "Frame Forward",
        "frame_backward": "Frame Backward",
        "move_to_folder": "Move to Target Folder",
    }
    
    def __init__(self, config_manager, parent=None):
        super().__init__(parent)
        self.config_manager = config_manager
        self.setWindowTitle("Settings")
        self.setMinimumSize(500, 550)
        self.keybind_buttons = {}
        
        self._setup_ui()
        self._apply_styles()
        
    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(16)
        
        # Auto-hide controls toggle
        controls_group = QFrame()
        controls_group.setStyleSheet(f"background-color: {COLORS['bg_medium']}; border-radius: 6px; padding: 8px;")
        controls_layout = QVBoxLayout(controls_group)
        
        self.auto_hide_cb = QPushButton("Auto-hide Controls Bar")
        self.auto_hide_cb.setCheckable(True)
        self.auto_hide_cb.setChecked(self.config_manager.get("auto_hide_controls") or False)
        self.auto_hide_cb.setStyleSheet(f"""
            QPushButton {{
                background-color: {COLORS['bg_light']};
                color: {COLORS['text_primary']};
                border: 1px solid {COLORS['border']};
                border-radius: 4px;
                padding: 8px;
                text-align: left;
            }}
            QPushButton:checked {{
                background-color: {COLORS['accent_blue']};
                border-color: {COLORS['accent_blue']};
            }}
        """)
        controls_layout.addWidget(self.auto_hide_cb)
        
        auto_hide_info = QLabel("Hide the button bar when mouse leaves the window")
        auto_hide_info.setStyleSheet(f"color: {COLORS['text_muted']}; font-size: 11px;")
        controls_layout.addWidget(auto_hide_info)
        
        layout.addWidget(controls_group)
        
        # Startup mode reset
        startup_group = QFrame()
        startup_group.setStyleSheet(f"background-color: {COLORS['bg_medium']}; border-radius: 6px; padding: 8px;")
        startup_layout = QVBoxLayout(startup_group)

        current_mode = self.config_manager.get("startup_mode") or "ask"
        mode_labels = {"ask": "Jedes Mal fragen", "viewer": "Nur zuschauen", "clips": "Eigene Clips"}
        startup_info = QLabel(f"Startup-Modus: {mode_labels.get(current_mode, current_mode)}")
        startup_info.setStyleSheet(f"color: {COLORS['text_secondary']}; font-size: 11px;")
        startup_layout.addWidget(startup_info)

        reset_startup_btn = QPushButton("Startup-Dialog zurücksetzen")
        reset_startup_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {COLORS['bg_light']};
                color: {COLORS['text_primary']};
                border: 1px solid {COLORS['border']};
                border-radius: 4px;
                padding: 8px;
                text-align: left;
            }}
            QPushButton:hover {{
                background-color: {COLORS['bg_medium']};
                border-color: {COLORS['text_muted']};
            }}
        """)
        reset_startup_btn.clicked.connect(lambda: self._reset_startup_mode(startup_info))
        startup_layout.addWidget(reset_startup_btn)

        layout.addWidget(startup_group)
        
        # Advanced info toggle
        info_group = QFrame()
        info_group.setStyleSheet(f"background-color: {COLORS['bg_medium']}; border-radius: 6px; padding: 8px;")
        info_group_layout = QVBoxLayout(info_group)

        self.advanced_info_cb = QPushButton("Erweiterte Infos anzeigen")
        self.advanced_info_cb.setCheckable(True)
        self.advanced_info_cb.setChecked(self.config_manager.get("show_advanced_info") or False)
        self.advanced_info_cb.setStyleSheet(f"""
            QPushButton {{
                background-color: {COLORS['bg_light']};
                color: {COLORS['text_primary']};
                border: 1px solid {COLORS['border']};
                border-radius: 4px;
                padding: 8px;
                text-align: left;
            }}
            QPushButton:checked {{
                background-color: {COLORS['accent_blue']};
                border-color: {COLORS['accent_blue']};
            }}
        """)
        info_group_layout.addWidget(self.advanced_info_cb)

        adv_info_desc = QLabel("Zeigt Dateigröße, Auflösung und Codec im Status und Activity-Feed")
        adv_info_desc.setStyleSheet(f"color: {COLORS['text_muted']}; font-size: 11px;")
        adv_info_desc.setWordWrap(True)
        info_group_layout.addWidget(adv_info_desc)

        layout.addWidget(info_group)
        
        # Dislike action dropdown
        dislike_group = QFrame()
        dislike_group.setStyleSheet(f"background-color: {COLORS['bg_medium']}; border-radius: 6px; padding: 8px;")
        dislike_group_layout = QVBoxLayout(dislike_group)

        dislike_label = QLabel("Dislike-Aktion")
        dislike_label.setStyleSheet(f"color: {COLORS['text_secondary']}; font-size: 11px;")
        dislike_group_layout.addWidget(dislike_label)

        self.dislike_combo = QComboBox()
        self.dislike_combo.addItem("Blacklist (aus Rotation entfernen)", "blacklist")
        self.dislike_combo.addItem("In Papierkorb verschieben", "trash")
        current_action = self.config_manager.get("dislike_action") or "blacklist"
        idx = self.dislike_combo.findData(current_action)
        if idx >= 0:
            self.dislike_combo.setCurrentIndex(idx)
        self.dislike_combo.setStyleSheet(f"""
            QComboBox {{
                background-color: {COLORS['bg_light']};
                color: {COLORS['text_primary']};
                border: 1px solid {COLORS['border']};
                border-radius: 4px;
                padding: 6px 8px;
            }}
            QComboBox::drop-down {{
                border: none;
            }}
            QComboBox QAbstractItemView {{
                background-color: {COLORS['bg_medium']};
                color: {COLORS['text_primary']};
                selection-background-color: {COLORS['accent_blue']};
                border: 1px solid {COLORS['border']};
            }}
        """)
        dislike_group_layout.addWidget(self.dislike_combo)

        dislike_desc = QLabel("Papierkorb: Verschiebt die Datei in einen .trash-Ordner im Clips-Verzeichnis. Kann mit 'Unblock' wiederhergestellt werden.")
        dislike_desc.setStyleSheet(f"color: {COLORS['text_muted']}; font-size: 10px;")
        dislike_desc.setWordWrap(True)
        dislike_group_layout.addWidget(dislike_desc)

        layout.addWidget(dislike_group)
        
        # Keybinds section
        keybind_label = QLabel("Keyboard Shortcuts")
        keybind_label.setStyleSheet(f"color: {COLORS['text_primary']}; font-size: 14px; font-weight: bold;")
        layout.addWidget(keybind_label)
        
        keybind_info = QLabel("Click a key button to change the shortcut")
        keybind_info.setStyleSheet(f"color: {COLORS['text_muted']}; font-size: 11px;")
        layout.addWidget(keybind_info)
        
        # Scrollable keybind list
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet(f"QScrollArea {{ border: none; background-color: transparent; }}")
        
        keybind_widget = QWidget()
        keybind_layout = QVBoxLayout(keybind_widget)
        keybind_layout.setSpacing(4)
        
        current_keybinds = self.config_manager.get("keybinds") or {}
        
        for action_id, label in self.KEYBIND_LABELS.items():
            row = QHBoxLayout()
            
            action_label = QLabel(label)
            action_label.setStyleSheet(f"color: {COLORS['text_secondary']}; min-width: 150px;")
            action_label.setFixedWidth(180)
            
            current_key = current_keybinds.get(action_id, "")
            key_btn = KeybindButton(current_key, action_id, self)
            key_btn.setFixedWidth(100)
            key_btn.setStyleSheet(f"background-color: {COLORS['bg_light']}; color: {COLORS['text_primary']}; padding: 4px 8px; border-radius: 4px; border: 1px solid {COLORS['border']};")
            self.keybind_buttons[action_id] = key_btn
            
            row.addWidget(action_label)
            row.addWidget(key_btn)
            row.addStretch()
            
            keybind_layout.addLayout(row)
            
        keybind_layout.addStretch()
        scroll.setWidget(keybind_widget)
        layout.addWidget(scroll, stretch=1)
        
        # Reset to defaults button
        reset_btn = QPushButton("Reset to Defaults")
        reset_btn.clicked.connect(self._reset_defaults)
        layout.addWidget(reset_btn)
        
        # Dialog buttons
        btn_layout = QHBoxLayout()
        
        save_btn = QPushButton("Save")
        save_btn.clicked.connect(self._save_and_close)
        save_btn.setStyleSheet(f"background-color: {COLORS['accent_green']}; color: white; font-weight: bold;")
        
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        
        btn_layout.addStretch()
        btn_layout.addWidget(cancel_btn)
        btn_layout.addWidget(save_btn)
        
        layout.addLayout(btn_layout)
    
    def handle_keybind_change(self, action_id, new_key, old_key):
        """Handle keybind change with conflict resolution (swap keys)"""
        # Find if new_key is already used by another action
        conflicting_action = None
        for other_action_id, btn in self.keybind_buttons.items():
            if other_action_id != action_id and btn.key_name == new_key:
                conflicting_action = other_action_id
                break
        
        # Update this action's button
        self.keybind_buttons[action_id].key_name = new_key
        self.keybind_buttons[action_id].setText(new_key)
        
        # If there was a conflict, swap: give the conflicting action our old key
        if conflicting_action:
            self.keybind_buttons[conflicting_action].key_name = old_key
            self.keybind_buttons[conflicting_action].setText(old_key)
            # Brief visual feedback for swap
            self.keybind_buttons[conflicting_action].setStyleSheet(
                f"background-color: {COLORS['accent_orange']}; color: {COLORS['bg_dark']}; padding: 4px 8px; border-radius: 4px;"
            )
            # Reset style after delay
            QTimer.singleShot(500, lambda: self.keybind_buttons[conflicting_action].setStyleSheet(
                f"background-color: {COLORS['bg_light']}; color: {COLORS['text_primary']}; padding: 4px 8px; border-radius: 4px; border: 1px solid {COLORS['border']};"
            ) if conflicting_action in self.keybind_buttons else None)
        
    def _reset_defaults(self):
        """Reset keybinds to defaults"""
        defaults = {
            "play_random": "Space", "play_pause": "P", "toggle_speed": "S",
            "skip_back": "Left", "skip_forward": "Right", "previous_clip": "Backspace",
            "volume_up": "Up", "volume_down": "Down", "mute": "M",
            "stop": "Escape", "reshuffle": "R", "block_clip": "Delete",
            "like_clip": "L", "open_explorer": "E", "toggle_autoplay": "A",
            "frame_forward": "Period", "frame_backward": "Comma"
        }
        for action_id, key in defaults.items():
            if action_id in self.keybind_buttons:
                self.keybind_buttons[action_id].key_name = key
                self.keybind_buttons[action_id].setText(key)

    def _reset_startup_mode(self, info_label):
        """Reset startup mode to 'ask' so the dialog appears again next launch."""
        self.config_manager.set("startup_mode", "ask")
        info_label.setText("Startup-Modus: Jedes Mal fragen")

    def _save_and_close(self):
        """Save settings and close dialog"""
        # Save auto-hide setting
        self.config_manager.set("auto_hide_controls", self.auto_hide_cb.isChecked())
        
        # Save advanced info setting
        self.config_manager.set("show_advanced_info", self.advanced_info_cb.isChecked())
        
        # Save dislike action
        self.config_manager.set("dislike_action", self.dislike_combo.currentData())
        
        # Save keybinds
        keybinds = {action_id: btn.key_name for action_id, btn in self.keybind_buttons.items()}
        self.config_manager.set("keybinds", keybinds)
        
        self.accept()
        
    def _apply_styles(self):
        self.setStyleSheet(f"""
            QDialog {{
                background-color: {COLORS['bg_dark']};
                color: {COLORS['text_primary']};
            }}
            QPushButton {{
                background-color: {COLORS['bg_light']};
                color: {COLORS['text_primary']};
                border: 1px solid {COLORS['border']};
                border-radius: 4px;
                padding: 8px 16px;
            }}
            QPushButton:hover {{
                background-color: {COLORS['bg_medium']};
                border-color: {COLORS['text_muted']};
            }}
            QLabel {{
                color: {COLORS['text_primary']};
            }}
        """)


# ============================================================================
# Startup Dialog
# ============================================================================

class StartupDialog(QDialog):
    """Startup dialog asking user to choose between viewer-only and clip-sharing mode."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Random Clip Player")
        self.setFixedSize(480, 320)
        self.chosen_mode = None  # "viewer" or "clips"

        layout = QVBoxLayout(self)
        layout.setSpacing(16)
        layout.setContentsMargins(24, 24, 24, 24)

        # Title
        title = QLabel("Willkommen!")
        title.setAlignment(Qt.AlignCenter)
        title.setStyleSheet(f"color: {COLORS['text_primary']}; font-size: 20px; font-weight: bold;")
        layout.addWidget(title)

        subtitle = QLabel("Was möchtest du tun?")
        subtitle.setAlignment(Qt.AlignCenter)
        subtitle.setStyleSheet(f"color: {COLORS['text_secondary']}; font-size: 13px;")
        layout.addWidget(subtitle)

        layout.addSpacing(8)

        # Card buttons row
        cards_layout = QHBoxLayout()
        cards_layout.setSpacing(12)

        # Card A: Viewer only
        viewer_card = self._make_card(
            "👀",
            "Nur zuschauen",
            "Direkt einer Session beitreten\nohne eigene Clips",
            COLORS['accent_blue'],
        )
        viewer_card.clicked.connect(self._choose_viewer)
        cards_layout.addWidget(viewer_card)

        # Card B: I have clips
        clips_card = self._make_card(
            "🎬",
            "Eigene Clips",
            "Clips-Ordner auswählen\nund teilen",
            COLORS['accent_green'],
        )
        clips_card.clicked.connect(self._choose_clips)
        cards_layout.addWidget(clips_card)

        layout.addLayout(cards_layout)

        layout.addSpacing(4)

        # "Don't ask again" checkbox
        self.remember_cb = QCheckBox("Auswahl merken (kann in Settings zurückgesetzt werden)")
        self.remember_cb.setStyleSheet(f"""
            QCheckBox {{
                color: {COLORS['text_muted']};
                font-size: 11px;
                spacing: 6px;
            }}
            QCheckBox::indicator {{
                width: 14px;
                height: 14px;
                border: 1px solid {COLORS['border']};
                border-radius: 3px;
                background-color: {COLORS['bg_dark']};
            }}
            QCheckBox::indicator:checked {{
                background-color: {COLORS['accent_blue']};
                border-color: {COLORS['accent_blue']};
            }}
        """)
        layout.addWidget(self.remember_cb, alignment=Qt.AlignCenter)

        self._apply_styles()

    def _make_card(self, icon: str, title: str, description: str, accent: str) -> QPushButton:
        btn = QPushButton(f"{icon}\n{title}\n\n{description}")
        btn.setFixedHeight(150)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {COLORS['bg_medium']};
                color: {COLORS['text_primary']};
                border: 2px solid {COLORS['border']};
                border-radius: 10px;
                font-size: 13px;
                padding: 16px;
                text-align: center;
            }}
            QPushButton:hover {{
                border-color: {accent};
                background-color: {COLORS['bg_light']};
            }}
            QPushButton:pressed {{
                background-color: {accent};
            }}
        """)
        return btn

    def _choose_viewer(self):
        self.chosen_mode = "viewer"
        self.accept()

    def _choose_clips(self):
        self.chosen_mode = "clips"
        self.accept()

    def _apply_styles(self):
        self.setStyleSheet(f"""
            QDialog {{
                background-color: {COLORS['bg_dark']};
            }}
        """)


# ============================================================================
# Custom Widgets
# ============================================================================

class TransferOverlay(QFrame):
    """Semi-transparent overlay shown on the video area during upload/download."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet("background: transparent;")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setVisible(False)
        self._start_time = 0.0
        self._direction = ""  # "upload" or "download"

        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignCenter)

        self._container = QFrame()
        self._container.setStyleSheet(f"""
            QFrame {{
                background-color: rgba(13, 17, 23, 200);
                border: 2px solid {COLORS['accent_blue']};
                border-radius: 10px;
                padding: 16px;
            }}
        """)
        container_layout = QVBoxLayout(self._container)
        container_layout.setSpacing(8)

        self._icon_label = QLabel("⬇")
        self._icon_label.setAlignment(Qt.AlignCenter)
        self._icon_label.setStyleSheet(f"color: {COLORS['accent_blue']}; font-size: 28px; background: transparent; border: none;")
        container_layout.addWidget(self._icon_label)

        self._text_label = QLabel("Downloading…")
        self._text_label.setAlignment(Qt.AlignCenter)
        self._text_label.setStyleSheet(f"color: {COLORS['text_primary']}; font-size: 13px; font-weight: bold; background: transparent; border: none;")
        container_layout.addWidget(self._text_label)

        self._progress_label = QLabel("")
        self._progress_label.setAlignment(Qt.AlignCenter)
        self._progress_label.setStyleSheet(f"color: {COLORS['text_secondary']}; font-size: 11px; background: transparent; border: none;")
        container_layout.addWidget(self._progress_label)

        self._bar = QFrame()
        self._bar.setFixedHeight(6)
        self._bar.setStyleSheet(f"background-color: {COLORS['bg_light']}; border-radius: 3px; border: none;")
        container_layout.addWidget(self._bar)

        self._bar_fill = QFrame(self._bar)
        self._bar_fill.setFixedHeight(6)
        self._bar_fill.setStyleSheet(f"background-color: {COLORS['accent_blue']}; border-radius: 3px; border: none;")
        self._bar_fill.setGeometry(0, 0, 0, 6)

        self._container.setFixedWidth(320)
        layout.addWidget(self._container)

    def _resize_to_parent(self):
        parent = self.parentWidget()
        if parent:
            self.setGeometry(parent.rect())

    def showEvent(self, event):
        super().showEvent(event)
        self._resize_to_parent()

    def start(self, direction: str):
        """Show the overlay for an upload or download."""
        import time as _time
        self._direction = direction
        self._start_time = _time.monotonic()
        icon = "⬆" if direction == "upload" else "⬇"
        label = "Uploading…" if direction == "upload" else "Downloading…"
        color = COLORS['accent_green'] if direction == "upload" else COLORS['accent_blue']
        self._icon_label.setText(icon)
        self._icon_label.setStyleSheet(f"color: {color}; font-size: 28px; background: transparent; border: none;")
        self._text_label.setText(label)
        self._progress_label.setText("")
        self._bar_fill.setGeometry(0, 0, 0, 6)
        self._container.setStyleSheet(f"""
            QFrame {{
                background-color: rgba(13, 17, 23, 200);
                border: 2px solid {color};
                border-radius: 10px;
                padding: 16px;
            }}
        """)
        self._resize_to_parent()
        self.setVisible(True)
        self.raise_()

    def update_progress(self, received: int, total: int):
        """Update progress bar and text."""
        import time as _time
        if total > 0:
            pct = min(100, int(received / total * 100))
            bar_width = int(self._bar.width() * pct / 100)
            self._bar_fill.setGeometry(0, 0, max(0, bar_width), 6)

            # Speed & ETA
            elapsed = _time.monotonic() - self._start_time
            speed = received / elapsed if elapsed > 0.5 else 0
            remaining_bytes = total - received
            eta = remaining_bytes / speed if speed > 0 else 0

            size_text = f"{self._fmt(received)} / {self._fmt(total)}  ({pct}%)"
            speed_text = f"{self._fmt(speed)}/s" if speed > 0 else ""
            eta_text = f"~{int(eta)}s left" if eta > 0 and pct < 100 else ""
            detail_parts = [p for p in [speed_text, eta_text] if p]
            detail = "  —  ".join(detail_parts)

            self._progress_label.setText(f"{size_text}\n{detail}" if detail else size_text)
        else:
            self._progress_label.setText(f"{self._fmt(received)} downloaded")

    def finish(self):
        """Hide the overlay."""
        self.setVisible(False)

    @staticmethod
    def _fmt(size_bytes):
        if size_bytes < 1024:
            return f"{size_bytes} B"
        elif size_bytes < 1024 * 1024:
            return f"{size_bytes / 1024:.0f} KB"
        elif size_bytes < 1024 * 1024 * 1024:
            return f"{size_bytes / (1024 * 1024):.1f} MB"
        else:
            return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


class ClickableSlider(QSlider):
    """Custom slider that responds to clicks anywhere on the track"""
    __slots__ = ()  # Memory optimization
    
    def __init__(self, orientation, parent=None):
        super().__init__(orientation, parent)
        self.setMouseTracking(True)
        
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            val = self.minimum() + ((self.maximum() - self.minimum()) * event.position().x()) / self.width()
            self.setValue(int(val))
            # Emit sliderPressed so the player knows we're dragging
            self.sliderPressed.emit()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            val = self.minimum() + ((self.maximum() - self.minimum()) * event.position().x()) / self.width()
            self.setValue(int(val))
            self.sliderReleased.emit()
        super().mouseReleaseEvent(event)


class DraggableWidget(QWidget):
    """A widget container that can be dragged to reorder (only when Alt is held)"""
    
    def __init__(self, widget, widget_id, parent=None):
        super().__init__(parent)
        self.widget_id = widget_id
        self.inner_widget = widget
        self._drag_start = None
        self._original_enabled = True
        
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(widget)
        
        self.setAcceptDrops(True)
        
        # Install event filter on the inner widget to intercept Alt+drag
        widget.installEventFilter(self)
        
    def eventFilter(self, obj, event):
        """Intercept mouse events on the button when Alt is held"""
        if obj == self.inner_widget:
            if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                if event.modifiers() & Qt.KeyboardModifier.AltModifier:
                    self._drag_start = event.pos()
                    return True  # Consume the event
            elif event.type() == QEvent.Type.MouseMove and self._drag_start:
                if event.modifiers() & Qt.KeyboardModifier.AltModifier:
                    if (event.pos() - self._drag_start).manhattanLength() > 10:
                        self._start_drag(event.pos())
                    return True
            elif event.type() == QEvent.Type.MouseButtonRelease:
                self._drag_start = None
        return super().eventFilter(obj, event)
    
    def _start_drag(self, pos):
        """Initiate the drag operation"""
        drag = QDrag(self)
        mime = QMimeData()
        mime.setText(self.widget_id)
        drag.setMimeData(mime)
        
        # Create pixmap of widget for visual drag
        pixmap = QPixmap(self.size())
        pixmap.fill(Qt.GlobalColor.transparent)
        self.render(pixmap)
        drag.setPixmap(pixmap)
        drag.setHotSpot(pos)
        
        # Visual feedback - highlight draggable items
        parent = self.parent()
        if parent and hasattr(parent, 'set_rearrange_mode'):
            parent.set_rearrange_mode(True)
        
        drag.exec(Qt.DropAction.MoveAction)
        
        if parent and hasattr(parent, 'set_rearrange_mode'):
            parent.set_rearrange_mode(False)
            
        self._drag_start = None
        
    def dragEnterEvent(self, event):
        if event.mimeData().hasText() and (event.keyboardModifiers() & Qt.KeyboardModifier.AltModifier):
            event.acceptProposedAction()
            # Highlight drop target
            self.setStyleSheet(f"background-color: {COLORS['accent_blue']}; border-radius: 4px;")
        else:
            event.ignore()
            
    def dragLeaveEvent(self, event):
        self.setStyleSheet("")
        super().dragLeaveEvent(event)
            
    def dropEvent(self, event):
        self.setStyleSheet("")
        source_id = event.mimeData().text()
        if source_id != self.widget_id:
            # Find parent layout and swap positions
            parent = self.parent()
            if parent and hasattr(parent, 'swap_widgets'):
                parent.swap_widgets(source_id, self.widget_id)
        event.acceptProposedAction()


class DraggableButtonBar(QWidget):
    """A container for draggable buttons with persistence"""
    
    BUTTON_SPACING = 4  # Consistent spacing between buttons
    
    def __init__(self, config_manager, parent=None):
        super().__init__(parent)
        self.config_manager = config_manager
        self.widget_map = {}  # widget_id -> DraggableWidget
        self._layout = QHBoxLayout(self)
        self._layout.setSpacing(self.BUTTON_SPACING)
        self._layout.setContentsMargins(0, 4, 0, 0)
        self.setAcceptDrops(True)
        self._rearrange_mode = False
        
    def set_rearrange_mode(self, enabled):
        """Enable/disable rearrange mode with visual feedback"""
        self._rearrange_mode = enabled
        for widget_id, draggable in self.widget_map.items():
            if enabled:
                # Show rearrange mode - add border, disable buttons
                draggable.setStyleSheet(f"border: 2px dashed {COLORS['accent_orange']}; border-radius: 6px; padding: 2px;")
                draggable.inner_widget.setEnabled(False)
            else:
                # Exit rearrange mode - restore normal state
                draggable.setStyleSheet("")
                draggable.inner_widget.setEnabled(True)
        
    def add_widget(self, widget, widget_id, stretch=0):
        """Add a widget with an ID for persistence"""
        draggable = DraggableWidget(widget, widget_id, self)
        self.widget_map[widget_id] = draggable
        self._layout.addWidget(draggable, stretch)
        
    def add_spacing(self, size):
        """Add spacing to layout"""
        self._layout.addSpacing(size)
        
    def add_fixed_widget(self, widget, stretch=0):
        """Add a non-draggable widget"""
        self._layout.addWidget(widget, stretch)
        
    def swap_widgets(self, source_id, target_id):
        """Swap two widgets in the layout"""
        if source_id not in self.widget_map or target_id not in self.widget_map:
            return
            
        source = self.widget_map[source_id]
        target = self.widget_map[target_id]
        
        source_idx = self._layout.indexOf(source)
        target_idx = self._layout.indexOf(target)
        
        if source_idx >= 0 and target_idx >= 0:
            # Remove both
            self._layout.removeWidget(source)
            self._layout.removeWidget(target)
            
            # Re-insert in swapped positions
            if source_idx < target_idx:
                self._layout.insertWidget(source_idx, target)
                self._layout.insertWidget(target_idx, source)
            else:
                self._layout.insertWidget(target_idx, source)
                self._layout.insertWidget(source_idx, target)
                
            # Save order
            self._save_order()
            
    def _save_order(self):
        """Save current widget order to config"""
        order = []
        for i in range(self._layout.count()):
            item = self._layout.itemAt(i)
            w = item.widget() if item else None
            if w is not None and isinstance(w, DraggableWidget):
                order.append(w.widget_id)
        self.config_manager.set("button_order", order)
        
    def restore_order(self, order):
        """Restore widget order from saved config"""
        if not order:
            return
            
        # Get current positions
        widgets_by_id = {}
        for widget_id, draggable in self.widget_map.items():
            idx = self._layout.indexOf(draggable)
            if idx >= 0:
                widgets_by_id[widget_id] = (draggable, idx)
        
        # Temporarily remove all draggable widgets
        for widget_id, (draggable, _) in widgets_by_id.items():
            self._layout.removeWidget(draggable)
            
        # Re-add in order, then remaining ones
        added = set()
        insert_pos = 0
        for widget_id in order:
            if widget_id in widgets_by_id:
                draggable, _ = widgets_by_id[widget_id]
                self._layout.insertWidget(insert_pos, draggable)
                added.add(widget_id)
                insert_pos += 1
                
        # Add any that weren't in the saved order
        for widget_id, (draggable, _) in widgets_by_id.items():
            if widget_id not in added:
                self._layout.insertWidget(insert_pos, draggable)
                insert_pos += 1


class SpeedButton(QPushButton):
    """Custom button that changes playback speed on scroll"""
    
    SPEEDS = [0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0]
    
    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self.current_speed = 1.0
        self.speed_changed = None  # Callback set by VideoPlayer
        self.setMinimumHeight(36)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._apply_style()
        
    def _apply_style(self):
        self.setStyleSheet(f"""
            QPushButton {{
                background-color: {COLORS['bg_light']};
                color: {COLORS['text_primary']};
                font-size: 12px;
                font-weight: 500;
                border: 1px solid {COLORS['border']};
                border-radius: 8px;
                padding: 10px 14px;
            }}
            QPushButton:hover {{
                background-color: {COLORS['border']};
                border-color: {COLORS['text_muted']};
            }}
            QPushButton:pressed {{ background-color: {COLORS['bg_medium']}; }}
            QPushButton:checked {{
                background-color: {COLORS['accent_blue']};
                border-color: {COLORS['accent_blue']};
            }}
            QPushButton:checked:hover {{ background-color: {COLORS['accent_blue_hover']}; }}
        """)
        
    def wheelEvent(self, event):
        """Handle mouse wheel to change speed"""
        try:
            idx = self.SPEEDS.index(self.current_speed)
        except ValueError:
            idx = 3  # Default to 1.0x
            
        if event.angleDelta().y() > 0:
            # Scroll up = faster
            idx = min(idx + 1, len(self.SPEEDS) - 1)
        else:
            # Scroll down = slower
            idx = max(idx - 1, 0)
            
        self.current_speed = self.SPEEDS[idx]
        self._update_text()
        
        # Emit signal if connected
        if self.speed_changed:
            self.speed_changed(self.current_speed)
            
    def _update_text(self):
        if self.current_speed == 1.0:
            self.setText("1.0x")
            self.setChecked(False)
        else:
            self.setText(f"{self.current_speed}x")
            self.setChecked(True)
            
    def set_speed(self, speed):
        """Externally set speed"""
        if speed in self.SPEEDS:
            self.current_speed = speed
            self._update_text()


class StyledButton(QPushButton):
    """Custom styled button with hover effects"""
    
    def __init__(self, text, color='default', parent=None):
        super().__init__(text, parent)
        self.color_scheme = color
        self.setMinimumHeight(44)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._apply_style()
        
    def _apply_style(self):
        styles = {
            'primary': f"""
                QPushButton {{
                    background-color: {COLORS['accent_green']};
                    color: {COLORS['text_primary']};
                    font-size: 14px;
                    font-weight: 600;
                    border: none;
                    border-radius: 8px;
                    padding: 10px 20px;
                }}
                QPushButton:hover {{ background-color: {COLORS['accent_green_hover']}; }}
                QPushButton:pressed {{ background-color: #196c2e; }}
                QPushButton:disabled {{
                    background-color: {COLORS['bg_light']};
                    color: {COLORS['text_muted']};
                }}
            """,
            'secondary': f"""
                QPushButton {{
                    background-color: {COLORS['accent_orange']};
                    color: {COLORS['bg_dark']};
                    font-size: 12px;
                    font-weight: 600;
                    border: none;
                    border-radius: 8px;
                    padding: 10px 14px;
                }}
                QPushButton:hover {{ background-color: {COLORS['accent_orange_hover']}; }}
                QPushButton:pressed {{ background-color: #b87d14; }}
                QPushButton:disabled {{
                    background-color: {COLORS['bg_light']};
                    color: {COLORS['text_muted']};
                }}
            """,
            'toggle': f"""
                QPushButton {{
                    background-color: {COLORS['bg_light']};
                    color: {COLORS['text_primary']};
                    font-size: 12px;
                    font-weight: 500;
                    border: 1px solid {COLORS['border']};
                    border-radius: 8px;
                    padding: 10px 14px;
                }}
                QPushButton:hover {{
                    background-color: {COLORS['border']};
                    border-color: {COLORS['text_muted']};
                }}
                QPushButton:pressed {{ background-color: {COLORS['bg_medium']}; }}
                QPushButton:checked {{
                    background-color: {COLORS['accent_blue']};
                    border-color: {COLORS['accent_blue']};
                }}
                QPushButton:checked:hover {{ background-color: {COLORS['accent_blue_hover']}; }}
            """,
            'default': f"""
                QPushButton {{
                    background-color: {COLORS['bg_light']};
                    color: {COLORS['text_primary']};
                    font-size: 12px;
                    font-weight: 500;
                    border: 1px solid {COLORS['border']};
                    border-radius: 8px;
                    padding: 10px 14px;
                }}
                QPushButton:hover {{
                    background-color: {COLORS['border']};
                    border-color: {COLORS['text_muted']};
                }}
                QPushButton:pressed {{ background-color: {COLORS['bg_medium']}; }}
                QPushButton:disabled {{
                    background-color: {COLORS['bg_medium']};
                    color: {COLORS['text_muted']};
                    border-color: {COLORS['bg_light']};
                }}
            """
        }
        self.setStyleSheet(styles.get(self.color_scheme, styles['default']))


# ============================================================================
# Video Queue Widget
# ============================================================================

class QueueWidget(QFrame):
    """Displays and manages the video queue in the session panel."""

    play_next_requested = Signal()         # User clicked "Play Next"
    remove_requested = Signal(str)         # video_id to remove
    reorder_requested = Signal(str, int)   # (video_id, new_index)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet(f"border: none;")
        self._queue_items: list = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        # Header row with label + play next button
        header_row = QHBoxLayout()
        header_row.setSpacing(4)
        label = QLabel("📋 Queue")
        label.setStyleSheet(f"color: {COLORS['text_secondary']}; font-size: 11px; border: none;")
        header_row.addWidget(label, stretch=1)

        self.queue_count_label = QLabel("0 items")
        self.queue_count_label.setStyleSheet(f"color: {COLORS['text_muted']}; font-size: 10px; border: none;")
        header_row.addWidget(self.queue_count_label)

        layout.addLayout(header_row)

        # Queue list
        self.queue_list = QListWidget()
        self.queue_list.setMaximumHeight(120)
        self.queue_list.setDragDropMode(QListWidget.InternalMove)
        self.queue_list.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.queue_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.queue_list.customContextMenuRequested.connect(self._show_context_menu)
        self.queue_list.model().rowsMoved.connect(self._on_rows_moved)
        self.queue_list.setStyleSheet(f"""
            QListWidget {{
                background-color: {COLORS['bg_dark']};
                border: 1px solid {COLORS['border']};
                border-radius: 4px;
                color: {COLORS['text_primary']};
                font-size: 10px;
            }}
            QListWidget::item {{
                padding: 3px 6px;
            }}
            QListWidget::item:selected {{
                background-color: {COLORS['bg_light']};
            }}
        """)
        layout.addWidget(self.queue_list)

        # Play Next button
        self.play_next_btn = QPushButton("⏭  Play Next in Queue")
        self.play_next_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play_next_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {COLORS['accent_blue']};
                color: {COLORS['text_primary']};
                border: none;
                border-radius: 6px;
                padding: 6px 10px;
                font-size: 11px;
                font-weight: 500;
            }}
            QPushButton:hover {{ opacity: 0.85; }}
            QPushButton:disabled {{
                background-color: {COLORS['bg_light']};
                color: {COLORS['text_muted']};
            }}
        """)
        self.play_next_btn.setEnabled(False)
        self.play_next_btn.clicked.connect(self.play_next_requested.emit)
        layout.addWidget(self.play_next_btn)

    def update_queue(self, items: list):
        """Replace the queue display with the given items."""
        self._queue_items = items
        self.queue_list.clear()
        for item in items:
            filename = item.get("filename", "unknown")
            added_by = item.get("added_by_name", "")
            display = f"{filename}"
            if added_by:
                display += f"  ({added_by})"
            list_item = QListWidgetItem(display)
            list_item.setData(Qt.ItemDataRole.UserRole, item.get("video_id", ""))
            self.queue_list.addItem(list_item)
        count = len(items)
        self.queue_count_label.setText(f"{count} item{'s' if count != 1 else ''}")
        self.play_next_btn.setEnabled(count > 0)

    def _show_context_menu(self, pos):
        """Right-click to remove an item from the queue."""
        item = self.queue_list.itemAt(pos)
        if not item:
            return
        video_id = item.data(Qt.ItemDataRole.UserRole)
        if not video_id:
            return
        from PySide6.QtWidgets import QMenu
        menu = QMenu(self)
        menu.setStyleSheet(f"""
            QMenu {{
                background-color: {COLORS['bg_medium']};
                color: {COLORS['text_primary']};
                border: 1px solid {COLORS['border']};
            }}
            QMenu::item {{ padding: 6px 24px; }}
            QMenu::item:selected {{ background-color: {COLORS['accent_red']}; }}
        """)
        remove_action = menu.addAction("🗑 Remove from Queue")
        viewport = self.queue_list.viewport()
        assert viewport is not None
        action = menu.exec(viewport.mapToGlobal(pos))
        if action == remove_action:
            self.remove_requested.emit(video_id)

    def _on_rows_moved(self):
        """Handle drag-and-drop reorder within the list."""
        # After internal move, read the new order and emit reorder for the moved item
        for i in range(self.queue_list.count()):
            item = self.queue_list.item(i)
            if not item:
                continue
            video_id = item.data(Qt.ItemDataRole.UserRole)
            # Find original position
            for j, orig in enumerate(self._queue_items):
                if orig.get("video_id") == video_id and j != i:
                    self.reorder_requested.emit(video_id, i)
                    return


# ============================================================================
# Session Panel (Watch Together)
# ============================================================================

class SessionPanel(QFrame):
    """Collapsible right-side panel for Watch Together session management."""

    # Signal to safely pass test results from background thread to UI
    _test_result_signal = Signal(bool, str)

    def __init__(self, config_manager, parent=None):
        super().__init__(parent)
        self.config_manager = config_manager
        self.session_client = None
        self._player = parent  # Reference to VideoPlayer
        self.setAcceptDrops(True)  # Enable drag & drop for video sharing
        self._queue_after_upload = False  # Flag: add to queue after upload completes

        # Pending sync state (set when joining mid-session)
        self._pending_sync_state: dict = {}

        self.setFixedWidth(280)
        self.setStyleSheet(f"""
            QFrame {{
                background-color: {COLORS['bg_medium']};
                border-left: 1px solid {COLORS['border']};
            }}
        """)

        self._test_result_signal.connect(self._show_test_result)
        self._setup_ui()

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        # Header
        header = QLabel("🎬  Watch Together")
        header.setStyleSheet(f"color: {COLORS['text_primary']}; font-size: 14px; font-weight: bold; border: none;")
        layout.addWidget(header)

        # ---- Connection Section ----
        self.connect_section = QWidget()
        self.connect_section.setStyleSheet("border: none;")
        conn_layout = QVBoxLayout(self.connect_section)
        conn_layout.setContentsMargins(0, 0, 0, 0)
        conn_layout.setSpacing(6)

        # Server Address + Port
        conn_layout.addWidget(self._make_label("Server Address"))
        session_cfg = self.config_manager.get("session") or {}
        
        server_row = QHBoxLayout()
        server_row.setSpacing(4)
        self.server_ip_input = self._make_input(session_cfg.get("server_ip", ""), "IP / hostname")
        self.server_port_input = self._make_input(session_cfg.get("server_port", "8765"), "Port")
        self.server_port_input.setFixedWidth(60)
        server_row.addWidget(self.server_ip_input, stretch=1)
        colon_label = QLabel(":")
        colon_label.setStyleSheet(f"color: {COLORS['text_secondary']}; font-size: 14px; font-weight: bold; border: none;")
        colon_label.setFixedWidth(8)
        server_row.addWidget(colon_label)
        server_row.addWidget(self.server_port_input)
        conn_layout.addLayout(server_row)

        # Optional server access key (only needed if the server sets RDM_ACCESS_KEY)
        self.server_key_input = self._make_input(
            session_cfg.get("server_key", ""), "Server key (optional)", password=True
        )
        conn_layout.addWidget(self.server_key_input)

        # Test connection button
        self.test_btn = QPushButton("Test Connection")
        self.test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.test_btn.setStyleSheet(self._btn_style())
        self.test_btn.clicked.connect(self._test_connection)
        conn_layout.addWidget(self.test_btn)

        self.connection_status = QLabel("")
        self.connection_status.setStyleSheet(f"color: {COLORS['text_muted']}; font-size: 10px; border: none;")
        self.connection_status.setWordWrap(True)
        conn_layout.addWidget(self.connection_status)

        conn_layout.addWidget(self._make_separator())

        # Username
        conn_layout.addWidget(self._make_label("Username"))
        self.username_input = self._make_input(session_cfg.get("username", ""), "Your display name")
        conn_layout.addWidget(self.username_input)

        conn_layout.addWidget(self._make_separator())

        # Create Room
        conn_layout.addWidget(self._make_label("Create Room"))
        self.create_pw_input = self._make_input("", "Room password", password=True)
        conn_layout.addWidget(self.create_pw_input)
        self.create_btn = QPushButton("🏠  Create Room")
        self.create_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.create_btn.setStyleSheet(self._btn_style(COLORS['accent_green']))
        self.create_btn.clicked.connect(self._create_room)
        conn_layout.addWidget(self.create_btn)

        conn_layout.addWidget(self._make_separator())

        # Join Room
        conn_layout.addWidget(self._make_label("Join Room"))
        self.join_code_input = self._make_input(session_cfg.get("last_room_code", ""), "Room code")
        conn_layout.addWidget(self.join_code_input)
        self.join_pw_input = self._make_input("", "Room password", password=True)
        conn_layout.addWidget(self.join_pw_input)
        self.join_btn = QPushButton("🔗  Join Room")
        self.join_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.join_btn.setStyleSheet(self._btn_style(COLORS['accent_blue']))
        self.join_btn.clicked.connect(self._join_room)
        conn_layout.addWidget(self.join_btn)

        layout.addWidget(self.connect_section)

        # ---- Active Session Section (hidden until connected) ----
        self.session_section = QWidget()
        self.session_section.setStyleSheet("border: none;")
        self.session_section.setVisible(False)
        sess_layout = QVBoxLayout(self.session_section)
        sess_layout.setContentsMargins(0, 0, 0, 0)
        sess_layout.setSpacing(6)

        # Room info + copy button
        room_row = QHBoxLayout()
        room_row.setSpacing(4)
        self.room_info_label = QLabel("")
        self.room_info_label.setStyleSheet(f"color: {COLORS['accent_green']}; font-size: 12px; font-weight: bold; border: none;")
        room_row.addWidget(self.room_info_label, stretch=1)

        self.copy_code_btn = QPushButton("📋 Copy")
        self.copy_code_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_code_btn.setFixedWidth(70)
        self.copy_code_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {COLORS['bg_light']};
                color: {COLORS['text_secondary']};
                border: 1px solid {COLORS['border']};
                border-radius: 4px;
                padding: 4px 8px;
                font-size: 10px;
            }}
            QPushButton:hover {{
                background-color: {COLORS['border']};
                color: {COLORS['text_primary']};
            }}
        """)
        self.copy_code_btn.clicked.connect(self._copy_room_code)
        room_row.addWidget(self.copy_code_btn)
        sess_layout.addLayout(room_row)

        # Ping display
        self.ping_label = QLabel("📶 Ping: —")
        self.ping_label.setStyleSheet(f"color: {COLORS['text_muted']}; font-size: 10px; border: none;")
        sess_layout.addWidget(self.ping_label)

        # Shared random pool toggle (host only)
        self.shared_pool_cb = QCheckBox("🎲 Shared random pool")
        self.shared_pool_cb.setToolTip("When on, Random Clip picks from a random user's gallery")
        self.shared_pool_cb.setStyleSheet(f"""
            QCheckBox {{
                color: {COLORS['text_secondary']};
                font-size: 11px;
                border: none;
                spacing: 6px;
            }}
            QCheckBox::indicator {{
                width: 14px;
                height: 14px;
                border: 1px solid {COLORS['border']};
                border-radius: 3px;
                background-color: {COLORS['bg_dark']};
            }}
            QCheckBox::indicator:checked {{
                background-color: {COLORS['accent_blue']};
                border-color: {COLORS['accent_blue']};
            }}
        """)
        self.shared_pool_cb.toggled.connect(self._on_shared_pool_toggled)
        sess_layout.addWidget(self.shared_pool_cb)

        # Per-user pool opt-in
        self.pool_opt_in_cb = QCheckBox("🎲 Meine Clips im Pool")
        self.pool_opt_in_cb.setToolTip("When on, your clips are available for the shared random pool")
        self.pool_opt_in_cb.setChecked(True)
        self.pool_opt_in_cb.setStyleSheet(self.shared_pool_cb.styleSheet())
        self.pool_opt_in_cb.toggled.connect(self._on_pool_opt_in_toggled)
        sess_layout.addWidget(self.pool_opt_in_cb)

        sess_layout.addWidget(self._make_separator())

        # Users list
        sess_layout.addWidget(self._make_label("Connected Users"))
        self.users_list = QListWidget()
        self.users_list.setMaximumHeight(120)
        self.users_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.users_list.customContextMenuRequested.connect(self._show_user_context_menu)
        self.users_list.setStyleSheet(f"""
            QListWidget {{
                background-color: {COLORS['bg_dark']};
                border: 1px solid {COLORS['border']};
                border-radius: 4px;
                color: {COLORS['text_primary']};
                font-size: 11px;
            }}
            QListWidget::item {{ padding: 3px 6px; }}
        """)
        sess_layout.addWidget(self.users_list)

        sess_layout.addWidget(self._make_separator())

        # Activity feed
        sess_layout.addWidget(self._make_label("Activity"))
        self.activity_feed = QListWidget()
        self.activity_feed.setMaximumHeight(100)
        self.activity_feed.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.activity_feed.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.activity_feed.setSelectionMode(QListWidget.NoSelection)
        self.activity_feed.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.activity_feed.setStyleSheet(f"""
            QListWidget {{
                background-color: {COLORS['bg_dark']};
                border: 1px solid {COLORS['border']};
                border-radius: 4px;
                color: {COLORS['text_muted']};
                font-size: 10px;
            }}
            QListWidget::item {{
                padding: 2px 6px;
                border: none;
            }}
        """)
        sess_layout.addWidget(self.activity_feed)

        sess_layout.addWidget(self._make_separator())

        # Share clip button
        self.share_btn = QPushButton("📤  Share a Clip")
        self.share_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.share_btn.setStyleSheet(self._btn_style(COLORS['accent_orange']))
        self.share_btn.clicked.connect(self._share_current_clip)
        sess_layout.addWidget(self.share_btn)

        # Add to Queue button
        self.add_to_queue_btn = QPushButton("📋  Add to Queue")
        self.add_to_queue_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_to_queue_btn.setStyleSheet(self._btn_style(COLORS['accent_blue']))
        self.add_to_queue_btn.clicked.connect(self._add_current_to_queue)
        sess_layout.addWidget(self.add_to_queue_btn)

        # Drop hint
        self.drop_hint = QLabel("📂  or drag && drop a video file here")
        self.drop_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.drop_hint.setStyleSheet(f"color: {COLORS['text_muted']}; font-size: 9px; border: none; font-style: italic;")
        sess_layout.addWidget(self.drop_hint)

        # Upload/download progress
        self.progress_label = QLabel("")
        self.progress_label.setStyleSheet(f"color: {COLORS['text_muted']}; font-size: 10px; border: none;")
        self.progress_label.setWordWrap(True)
        sess_layout.addWidget(self.progress_label)

        sess_layout.addWidget(self._make_separator())

        # Now playing
        self.now_playing_label = QLabel("Nothing playing")
        self.now_playing_label.setStyleSheet(f"color: {COLORS['text_secondary']}; font-size: 11px; border: none;")
        self.now_playing_label.setWordWrap(True)
        sess_layout.addWidget(self.now_playing_label)

        sess_layout.addWidget(self._make_separator())

        # Video Queue
        self.queue_widget = QueueWidget()
        self.queue_widget.play_next_requested.connect(self._on_play_next_requested)
        self.queue_widget.remove_requested.connect(self._on_queue_item_removed)
        self.queue_widget.reorder_requested.connect(self._on_queue_item_reordered)
        sess_layout.addWidget(self.queue_widget)

        sess_layout.addWidget(self._make_separator())

        # Disconnect button
        self.disconnect_btn = QPushButton("❌  Disconnect")
        self.disconnect_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.disconnect_btn.setStyleSheet(self._btn_style(COLORS['accent_red']))
        self.disconnect_btn.clicked.connect(self._disconnect)
        sess_layout.addWidget(self.disconnect_btn)

        sess_layout.addStretch()
        layout.addWidget(self.session_section)

        layout.addStretch()

    # ---- Helpers ----

    def _make_label(self, text):
        lbl = QLabel(text)
        lbl.setStyleSheet(f"color: {COLORS['text_secondary']}; font-size: 11px; border: none;")
        return lbl

    def _make_input(self, value, placeholder, password=False):
        from PySide6.QtWidgets import QLineEdit
        inp = QLineEdit(value)
        inp.setPlaceholderText(placeholder)
        if password:
            inp.setEchoMode(QLineEdit.Password)
        inp.setStyleSheet(f"""
            QLineEdit {{
                background-color: {COLORS['bg_dark']};
                color: {COLORS['text_primary']};
                border: 1px solid {COLORS['border']};
                border-radius: 4px;
                padding: 6px 8px;
                font-size: 12px;
            }}
            QLineEdit:focus {{
                border-color: {COLORS['accent_blue']};
            }}
        """)
        return inp

    def _make_separator(self):
        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        sep.setStyleSheet(f"background-color: {COLORS['border']}; border: none; max-height: 1px;")
        return sep

    # ---- Activity Feed ----

    _VIDEO_EXTENSIONS = VIDEO_EXTENSIONS  # Reuse the module-level constant

    def add_activity(self, text):
        """Add an entry to the activity feed (max 50 items, auto-scrolls)."""
        if not hasattr(self, 'activity_feed'):
            return
        self.activity_feed.addItem(text)
        while self.activity_feed.count() > 50:
            self.activity_feed.takeItem(0)
        self.activity_feed.scrollToBottom()

    # ---- Drag & Drop ----

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile():
                    ext = os.path.splitext(url.toLocalFile())[1].lower()
                    if ext in self._VIDEO_EXTENSIONS:
                        event.acceptProposedAction()
                        return
        event.ignore()

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        if not event.mimeData().hasUrls():
            event.ignore()
            return
        for url in event.mimeData().urls():
            if url.isLocalFile():
                filepath = url.toLocalFile()
                ext = os.path.splitext(filepath)[1].lower()
                if ext in self._VIDEO_EXTENSIONS:
                    event.acceptProposedAction()
                    self._share_dropped_file(filepath)
                    return
        event.ignore()

    def _share_dropped_file(self, filepath):
        """Upload a dropped video file to the session."""
        if not self.session_client or not self.session_client.is_connected:
            self.progress_label.setText("Not connected — can't share")
            return
        filename = os.path.basename(filepath)
        self.progress_label.setText(f"⏳ Uploading {filename}...")
        self.add_activity(f"📤 You shared {filename}")
        self.session_client.upload_and_play(filepath)

    def _btn_style(self, bg=None):
        bg = bg or COLORS['bg_light']
        return f"""
            QPushButton {{
                background-color: {bg};
                color: {COLORS['text_primary']};
                border: none;
                border-radius: 6px;
                padding: 8px 12px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton:hover {{ opacity: 0.85; }}
            QPushButton:pressed {{ opacity: 0.7; }}
        """

    # ---- Actions ----

    def _save_session_config(self):
        session_cfg = self.config_manager.get("session") or {}
        session_cfg["server_ip"] = self.server_ip_input.text().strip()
        session_cfg["server_port"] = self.server_port_input.text().strip() or "8765"
        session_cfg["server_key"] = self.server_key_input.text().strip()
        session_cfg["username"] = self.username_input.text().strip()
        self.config_manager.set("session", session_cfg)

    def _get_server_url(self):
        """Build the full server URL from IP + Port fields."""
        ip = self.server_ip_input.text().strip()
        port = self.server_port_input.text().strip() or "8765"
        if not ip:
            return None
        return f"{ip}:{port}"

    def _test_connection(self):
        if not SESSION_AVAILABLE:
            self.connection_status.setText("❌ Session module not available (check dependencies)")
            return
        server = self._get_server_url()
        if not server:
            self.connection_status.setText("❌ Enter a server address")
            return
        self.connection_status.setText("⏳ Testing...")
        self.connection_status.setStyleSheet(f"color: {COLORS['text_muted']}; font-size: 10px; border: none;")
        # Run test in background so UI doesn't freeze
        import threading
        def test():
            if SessionClient is None:
                self._test_result_signal.emit(False, "Session module not available")
                return
            client = SessionClient()
            ok, msg = client.test_connection(server)
            self._test_result_signal.emit(ok, msg)
        threading.Thread(target=test, daemon=True).start()

    def _show_test_result(self, ok, msg):
        color = COLORS['accent_green'] if ok else COLORS['accent_red']
        icon = "✅" if ok else "❌"
        self.connection_status.setText(f"{icon} {msg}")
        self.connection_status.setStyleSheet(f"color: {color}; font-size: 10px; border: none;")
        if ok:
            self._save_session_config()

    def _create_room(self):
        if not SESSION_AVAILABLE:
            self.connection_status.setText("❌ Session module not available")
            return
        server = self._get_server_url()
        username = self.username_input.text().strip()
        password = self.create_pw_input.text()
        if not server:
            self.connection_status.setText("❌ Enter a server address")
            return
        if not username:
            self.connection_status.setText("❌ Enter a username")
            return
        if not password or len(password) < 4:
            self.connection_status.setText("❌ Password must be at least 4 characters")
            return

        self._save_session_config()
        self.connection_status.setText("⏳ Creating room...")

        if SessionClient is None:
            self.connection_status.setText("❌ Session module not available")
            return
        self.session_client = SessionClient()
        self._connect_signals()
        self.session_client.create_room(server, username, password, self.server_key_input.text())

    def _join_room(self):
        if not SESSION_AVAILABLE:
            self.connection_status.setText("❌ Session module not available")
            return
        server = self._get_server_url()
        username = self.username_input.text().strip()
        room_code = self.join_code_input.text().strip().upper()
        password = self.join_pw_input.text()
        if not server:
            self.connection_status.setText("❌ Enter a server address")
            return
        if not username:
            self.connection_status.setText("❌ Enter a username")
            return
        if not room_code:
            self.connection_status.setText("❌ Enter a room code")
            return
        if not password:
            self.connection_status.setText("❌ Enter the room password")
            return

        self._save_session_config()
        session_cfg = self.config_manager.get("session") or {}
        session_cfg["last_room_code"] = room_code
        self.config_manager.set("session", session_cfg)

        self.connection_status.setText("⏳ Joining room...")

        if SessionClient is None:
            self.connection_status.setText("❌ Session module not available")
            return
        self.session_client = SessionClient()
        self._connect_signals()
        self.session_client.join_room(server, username, room_code, password, self.server_key_input.text())

    def _disconnect(self):
        if self.session_client:
            self.session_client.disconnect()
        self._show_disconnected("Disconnected")

    def _copy_room_code(self):
        """Copy the room code to clipboard."""
        if self.session_client and self.session_client.room_code:
            clipboard = QApplication.clipboard()
            if clipboard:
                clipboard.setText(self.session_client.room_code)
            self.copy_code_btn.setText("✅ Copied!")
            copy_btn = self.copy_code_btn
            QTimer.singleShot(1500, lambda: copy_btn.setText("📋 Copy"))

    def _pick_clip_file(self) -> str:
        """Open a file picker starting in the clips folder. Returns path or empty string."""
        start_dir = ""
        if self._player and self._player.clips_folder and os.path.isdir(self._player.clips_folder):
            start_dir = self._player.clips_folder
        exts = " ".join(f"*{e}" for e in sorted(VIDEO_EXTENSIONS))
        path, _ = QFileDialog.getOpenFileName(
            self, "Select a clip", start_dir, f"Video files ({exts});;All files (*)"
        )
        return path

    def _share_current_clip(self):
        if not self.session_client or not self.session_client.is_connected:
            self.progress_label.setText("Not connected")
            return
        filepath = self._pick_clip_file()
        if not filepath:
            return
        self.progress_label.setText("⏳ Uploading...")
        self.session_client.upload_and_play(filepath)

    # ---- Signal Wiring ----

    def _connect_signals(self):
        assert self.session_client is not None
        c = self.session_client.signals
        c.connected.connect(self._on_connected)
        c.disconnected.connect(self._show_disconnected)
        c.connection_error.connect(self._on_error)
        c.room_created.connect(self._on_room_created)
        c.room_joined.connect(self._on_room_joined)
        c.room_error.connect(self._on_error)
        c.user_joined.connect(self._on_user_joined)
        c.user_left.connect(self._on_user_left)
        c.user_kicked.connect(self._on_user_kicked)
        c.kicked.connect(self._on_kicked)
        c.upload_progress.connect(self._on_upload_progress)
        c.download_progress.connect(self._on_download_progress)
        c.video_uploaded.connect(self._on_video_uploaded)
        c.video_ready.connect(self._on_video_ready)
        c.ping_result.connect(self._on_ping_result)
        c.sync_to_video.connect(self._on_sync_to_video)

        # Ready-sync signals
        c.prepare_video.connect(self._on_prepare_video)
        c.all_ready.connect(self._on_all_ready)
        c.ready_progress.connect(self._on_ready_progress)

        # Shared pool: server asks us to provide a random clip
        if self._player:
            c.random_clip_requested.connect(self._player._on_random_clip_requested)
        c.shared_pool_changed.connect(self._on_shared_pool_changed)
        c.pool_opt_in_changed.connect(self._on_pool_opt_in_changed)
        c.random_failed.connect(self._on_random_failed)
        if self._player:
            c.pool_reset.connect(self._player._on_pool_reset)

        # Prefetch signals
        if self._player:
            c.prefetch_clip_requested.connect(self._player._on_prefetch_clip_requested)
            c.prefetch_available.connect(self._player._on_prefetch_available)

        # Transition lock — server rejected our play_video because one is pending
        c.transition_busy.connect(self._on_transition_busy)

        # Queue signals
        c.queue_updated.connect(self._on_queue_updated)

        # Playback signals → forwarded to VideoPlayer (and logged in activity)
        if self._player:
            c.remote_play.connect(self._on_activity_play)
            c.remote_pause.connect(self._on_activity_pause)
            c.remote_seek.connect(self._on_activity_seek)
            c.remote_speed.connect(self._on_activity_speed)
            c.remote_play_video.connect(self._on_activity_play_video)
            c.position_heartbeat.connect(self._player._on_position_heartbeat)

    # ---- Handlers ----

    def _on_activity_play(self, position, username):
        self.add_activity(f"▶ {username} pressed play")
        if self._player:
            self._player._on_remote_play(position, username)

    def _on_activity_pause(self, position, username):
        self.add_activity(f"⏸ {username} paused")
        if self._player:
            self._player._on_remote_pause(position, username)

    def _on_activity_seek(self, position, username):
        self.add_activity(f"⏩ {username} seeked")
        if self._player:
            self._player._on_remote_seek(position, username)

    def _on_activity_speed(self, speed, username):
        self.add_activity(f"⚡ {username} set speed {speed}x")
        if self._player:
            self._player._on_remote_speed(speed, username)

    def _on_activity_play_video(self, video_id, filename, username):
        self.add_activity(f"🎬 {username} shared {filename}")
        if self._player:
            self._player._on_remote_play_video(video_id, filename, username)

    def _on_connected(self):
        self.connection_status.setText("✅ WebSocket connected")
        self.connection_status.setStyleSheet(f"color: {COLORS['accent_green']}; font-size: 10px; border: none;")

    def _on_room_created(self, room_code, user_id):
        self.room_info_label.setText(f"Room: {room_code}")
        self.connect_section.setVisible(False)
        self.session_section.setVisible(True)
        self.users_list.clear()
        self.activity_feed.clear()
        username = self.username_input.text().strip()
        self.users_list.addItem(f"👑 {username} (you) 🎲")
        self._users_data = [{"user_id": user_id, "username": username, "pool_opted_in": True}]
        self.add_activity(f"🏠 Room {room_code} created")
        # Host always has control over shared pool toggle
        self.shared_pool_cb.setEnabled(True)
        self.shared_pool_cb.setToolTip("When on, Random Clip picks from a random user's gallery")
        # Update connection dot
        if self._player:
            self._player._update_session_dot(True)

    def _on_room_joined(self, data):
        if isinstance(data, dict):
            room_code = data.get("room_code", (self.session_client.room_code if self.session_client else "") or "")
            users = data.get("users", [])
        else:
            room_code = (self.session_client.room_code if self.session_client else "") or ""
            users = []
        self.room_info_label.setText(f"Room: {room_code}")
        self.connect_section.setVisible(False)
        self.session_section.setVisible(True)
        # Only clear activity if this is the first join (not a reconnect)
        was_reconnect = self.activity_feed.count() > 0
        self._update_users_list(users)
        # Sync shared pool state from server
        if isinstance(data, dict):
            shared_pool = data.get("shared_pool", False)
            self.shared_pool_cb.blockSignals(True)
            self.shared_pool_cb.setChecked(shared_pool)
            self.shared_pool_cb.blockSignals(False)
            if self._player:
                self._player._session_shared_pool = shared_pool
        # Disable shared pool toggle for non-host users
        is_host = bool(self.session_client and self.session_client.is_host)
        self.shared_pool_cb.setEnabled(is_host)
        if not is_host:
            self.shared_pool_cb.setToolTip("Only the host can toggle the shared random pool")
        else:
            self.shared_pool_cb.setToolTip("When on, Random Clip picks from a random user's gallery")
        if was_reconnect:
            self.add_activity("🔄 Reconnected")
        else:
            self.add_activity(f"🔗 Joined room {room_code}")
        # Update connection dot
        if self._player:
            self._player._update_session_dot(True)
        # Send initial pool opt-in with clip count so server knows we're eligible
        if self.session_client and self.session_client.is_connected and self._player:
            clip_count = len(self._player.play_queue)
            opted_in = self.pool_opt_in_cb.isChecked()
            self.session_client.send_pool_opt_in(opted_in, clip_count)

    def _on_sync_to_video(self, video_id, filename, playback_state):
        """Sync to the video currently playing when joining mid-session."""
        self.add_activity(f"🔄 Syncing to: {filename}")
        self.now_playing_label.setText(f"▶ {filename}")
        self._pending_sync_state = playback_state  # Will be applied once video loads
        if self._player:
            self._player._set_session_phase(SessionPhase.SYNCING, video_id)

        # Stream from URL immediately — don't wait for full download
        local_path = self.session_client.get_local_video_path(video_id) if self.session_client else None
        stream_url = self.session_client.get_stream_url(video_id) if self.session_client else None
        source = local_path or stream_url
        if source and self._player:
            self.progress_label.setText("▶ Loading stream...")
            self._player._play_session_video(video_id, source)
            position = playback_state.get('position', 0.0)
            speed = playback_state.get('speed', 1.0)
            is_playing = playback_state.get('playing', False)
            def _apply_sync():
                if not self._player or not self._player.player:
                    return
                self._player._ignore_remote = True
                if position > 0.01:
                    self._player.player.seek(position, reference='absolute')
                if speed != 1.0:
                    self._player.player.speed = speed
                    self._player.slow_mo_btn.set_speed(speed)
                if not is_playing:
                    self._player.player.pause = True
                    self._player.play_btn.setText("▶  Play")
                self._player._ignore_remote = False
                self.add_activity("🔄 Synced to position")
            QTimer.singleShot(500, _apply_sync)
            self._player._set_session_phase(SessionPhase.IDLE)
            self._pending_sync_state = {}
        else:
            # No stream URL and no local path — download will trigger video_ready
            if self.session_client:
                self.session_client.download_video(video_id)

    def _on_user_joined(self, username, users):
        self._update_users_list(users)
        self.add_activity(f"👋 {username} joined")
        self.progress_label.setText(f"👋 {username} joined")
        QTimer.singleShot(3000, lambda: self.progress_label.setText(""))

    def _on_user_left(self, username, users):
        self._update_users_list(users)
        self.add_activity(f"👋 {username} left")
        self.progress_label.setText(f"👋 {username} left")
        QTimer.singleShot(3000, lambda: self.progress_label.setText(""))

    def _on_user_kicked(self, username, kicked_by, users):
        self._update_users_list(users)
        self.add_activity(f"🚫 {username} was kicked by {kicked_by}")
        self.progress_label.setText(f"🚫 {username} was kicked")
        QTimer.singleShot(3000, lambda: self.progress_label.setText(""))

    def _on_kicked(self, message):
        """We were kicked from the room."""
        self.add_activity(f"🚫 {message}")
        self._show_disconnected(message)

    def _update_users_list(self, users):
        self.users_list.clear()
        self._users_data = users  # Store for kick context menu
        for u in users:
            uid = u.get("user_id", "")
            uname = u.get("username", "Unknown")
            prefix = "👑 " if self.session_client and uid == self.session_client._host_id else ""
            suffix = " (you)" if self.session_client and uid == self.session_client.user_id else ""
            pool_icon = " 🎲" if u.get("pool_opted_in") else ""
            self.users_list.addItem(f"{prefix}{uname}{suffix}{pool_icon}")

    def _show_user_context_menu(self, pos):
        """Right-click context menu on users list — host can kick."""
        if not self.session_client or not self.session_client.is_host:
            return
        item = self.users_list.itemAt(pos)
        if not item:
            return
        row = self.users_list.row(item)
        if not hasattr(self, '_users_data') or row >= len(self._users_data):
            return
        user = self._users_data[row]
        uid = user.get("user_id", "")
        uname = user.get("username", "")
        # Can't kick yourself
        if uid == self.session_client.user_id:
            return
        from PySide6.QtWidgets import QMenu
        menu = QMenu(self)
        menu.setStyleSheet(f"""
            QMenu {{
                background-color: {COLORS['bg_medium']};
                color: {COLORS['text_primary']};
                border: 1px solid {COLORS['border']};
            }}
            QMenu::item {{ padding: 6px 24px; }}
            QMenu::item:selected {{ background-color: {COLORS['accent_red']}; }}
        """)
        kick_action = menu.addAction(f"🚫 Kick {uname}")
        viewport = self.users_list.viewport()
        assert viewport is not None
        action = menu.exec(viewport.mapToGlobal(pos))
        if action == kick_action:
            self.session_client.send_kick(uid)
            self.add_activity(f"🚫 You kicked {uname}")

    def _on_error(self, msg):
        self.connection_status.setText(f"❌ {msg}")
        self.connection_status.setStyleSheet(f"color: {COLORS['accent_red']}; font-size: 10px; border: none;")
        # Clear phase on error so user can try again
        if self._player:
            self._player._set_session_phase(SessionPhase.IDLE)
            self._player._operation_status = ""
            self._player._prefetch_video_id = None

    def _on_transition_busy(self, msg):
        """Server rejected our play_video — another transition is in progress."""
        self.add_activity(f"⏳ {msg}")
        self.progress_label.setText(f"⏳ {msg}")
        QTimer.singleShot(3000, lambda: self.progress_label.setText(""))
        # Reset phase so user can retry
        if self._player:
            self._player._set_session_phase(SessionPhase.IDLE)
            self._player.status_label.setText(f"⏳ {msg}")
            QTimer.singleShot(3000, self._player._update_status_bar)

    # ---- Queue handlers ----

    def _on_queue_updated(self, items: list):
        """Server sent updated queue list."""
        self.queue_widget.update_queue(items)
        if self._player:
            self._player._session_queue = items

    def _on_play_next_requested(self):
        """User clicked 'Play Next' — tell the server."""
        if self.session_client:
            self.session_client.send_queue_play_next()

    def _on_queue_item_removed(self, video_id: str):
        """User removed item from queue via context menu."""
        if self.session_client:
            self.session_client.send_queue_remove(video_id)

    def _on_queue_item_reordered(self, video_id: str, new_index: int):
        """User drag-dropped an item to a new position."""
        if self.session_client:
            self.session_client.send_queue_reorder(video_id, new_index)

    def _add_current_to_queue(self):
        """Pick a clip via file dialog and add to queue."""
        if not self.session_client or not self._player:
            return
        filepath = self._pick_clip_file()
        if not filepath:
            return
        filename = os.path.basename(filepath)
        # Check if already uploaded — if so, add directly; otherwise upload first
        video_id = None
        for vid, info in self.session_client._videos.items():
            if info.get("filename") == filename:
                video_id = vid
                break
        if video_id:
            self.session_client.send_queue_add(video_id)
            self.add_activity(f"📋 Added {filename} to queue")
        else:
            # Upload then queue — use a flag to queue after upload
            self._queue_after_upload = True
            self.progress_label.setText("⏳ Uploading to queue...")
            self.add_activity(f"📤 Uploading {filename} for queue...")
            self.session_client.upload_video(filepath)

    def _show_disconnected(self, reason=""):
        self.connect_section.setVisible(True)
        self.session_section.setVisible(False)
        self.connection_status.setText(f"Disconnected: {reason}" if reason else "Disconnected")
        self.connection_status.setStyleSheet(f"color: {COLORS['text_muted']}; font-size: 10px; border: none;")
        self.session_client = None
        self.shared_pool_cb.blockSignals(True)
        self.shared_pool_cb.setChecked(False)
        self.shared_pool_cb.setEnabled(True)
        self.shared_pool_cb.blockSignals(False)
        # Update connection dot and reset shared pool
        if self._player:
            self._player._update_session_dot(False)
            self._player._session_shared_pool = False
            self._player._set_session_phase(SessionPhase.IDLE)
            self._player._operation_status = ""
            self._player._heartbeat_timer.stop()
            self._player._prefetch_video_id = None
            self._player._prefetch_timer.stop()
            self._player._session_queue = []
        self.queue_widget.update_queue([])

    def _on_upload_progress(self, sent, total):
        if total > 0:
            pct = int(sent / total * 100)
            self.progress_label.setText(f"⬆ Uploading: {pct}% ({sent // 1024}KB / {total // 1024}KB)")
        # Forward to video overlay
        if self._player and hasattr(self._player, '_transfer_overlay'):
            overlay = self._player._transfer_overlay
            if not overlay.isVisible():
                overlay.start("upload")
            overlay.update_progress(sent, total)

    def _on_download_progress(self, recv, total):
        # Suppress download UI during background caching (stream already playing)
        phase = self._player._session_phase if self._player else SessionPhase.IDLE
        if phase in (SessionPhase.READY_WAIT, SessionPhase.IDLE):
            return
        if total > 0:
            pct = int(recv / total * 100)
            self.progress_label.setText(f"⬇ Downloading: {pct}%")
        else:
            self.progress_label.setText(f"⬇ Downloading: {recv // 1024}KB")
        # Forward to video overlay
        if self._player and hasattr(self._player, '_transfer_overlay'):
            overlay = self._player._transfer_overlay
            if not overlay.isVisible():
                overlay.start("download")
            overlay.update_progress(recv, total)

    def _on_video_uploaded(self, video_id, filename, size, uploader):
        self.progress_label.setText(f"📤 {uploader} shared: {filename}")
        QTimer.singleShot(5000, lambda: self.progress_label.setText(""))
        # Hide overlay
        if self._player and hasattr(self._player, '_transfer_overlay'):
            self._player._transfer_overlay.finish()
        # If we uploaded for queueing, add to queue now
        if self._queue_after_upload and self.session_client:
            self._queue_after_upload = False
            self.session_client.send_queue_add(video_id)
            self.add_activity(f"📋 Added {filename} to queue")

    def _on_video_ready(self, video_id, local_path):
        self.progress_label.setText("✅ Video ready")
        self.now_playing_label.setText(f"▶ {os.path.basename(local_path)}")
        # Hide overlay
        if self._player and hasattr(self._player, '_transfer_overlay'):
            self._player._transfer_overlay.finish()

        # Prefetch downloads complete silently — don't interrupt playback
        if self._player and video_id == self._player._prefetch_video_id:
            QTimer.singleShot(3000, lambda: self.progress_label.setText(""))
            return

        phase = self._player._session_phase if self._player else SessionPhase.IDLE
        phase_vid = self._player._phase_video_id if self._player else None

        # READY_WAIT: we're already streaming from URL — just cache the local path,
        # don't reload the video (it's already loaded/paused).
        if phase == SessionPhase.READY_WAIT and phase_vid == video_id:
            QTimer.singleShot(3000, lambda: self.progress_label.setText(""))
            return

        # If this was a join-in-progress sync — download finished after we
        # already started streaming.  Don't interrupt if already playing.
        if phase == SessionPhase.SYNCING and phase_vid == video_id:
            if self._player:
                # Only load from local if we haven't started playing yet
                cur = self._player.current_video or ""
                already_playing = cur.startswith("http://") or cur.startswith("https://") or os.path.normpath(cur) == os.path.normpath(local_path)
                if not already_playing:
                    self._player._play_session_video(video_id, local_path)
                sync_state = getattr(self, '_pending_sync_state', {})
                if sync_state:
                    position = sync_state.get('position', 0.0)
                    speed = sync_state.get('speed', 1.0)
                    is_playing = sync_state.get('playing', False)
                    def _apply_sync():
                        if not self._player or not self._player.player:
                            return
                        self._player._ignore_remote = True
                        if position > 0.01:
                            self._player.player.seek(position, reference='absolute')
                        if speed != 1.0:
                            self._player.player.speed = speed
                            self._player.slow_mo_btn.set_speed(speed)
                        if not is_playing:
                            self._player.player.pause = True
                            self._player.play_btn.setText("▶  Play")
                        self._player._ignore_remote = False
                        self.add_activity("🔄 Synced to position")
                    QTimer.singleShot(500, _apply_sync)
            if self._player:
                self._player._set_session_phase(SessionPhase.IDLE)
            self._pending_sync_state = {}
            QTimer.singleShot(3000, lambda: self.progress_label.setText(""))
            return

        # DOWNLOADING: _on_prepare_video already streamed from URL — this is
        # just the background cache finishing.  Ignore (already in READY_WAIT).
        if phase == SessionPhase.DOWNLOADING and phase_vid == video_id:
            # Fallback: if prepare_video didn't stream (no URL), load now
            if self._player and not self._player.current_video:
                self._player._load_session_video(local_path)
                self._player._set_session_phase(SessionPhase.READY_WAIT, video_id)
                QTimer.singleShot(100, lambda: self._pause_and_report_ready(video_id))
            QTimer.singleShot(3000, lambda: self.progress_label.setText(""))
            return

        # Host uploaded this clip — load, pause, wait for all_ready
        if self.session_client and self.session_client.is_connected and phase == SessionPhase.UPLOADING:
            if self._player:
                self._player._phase_video_id = video_id  # Now known after upload
                self._player._load_session_video(local_path)
                QTimer.singleShot(100, lambda: self._host_wait_for_ready(video_id))
            QTimer.singleShot(3000, lambda: self.progress_label.setText(""))
            return

        # If already streaming this video, just swap to local path — don't restart
        if self._player and self.session_client:
            cur = self._player.current_video or ""
            stream_url = self.session_client.get_stream_url(video_id)
            if stream_url and cur == stream_url:
                self._player.current_video = local_path
                QTimer.singleShot(3000, lambda: self.progress_label.setText(""))
                return

        # Fallback: connected or not — just play
        if self._player:
            self._player._play_session_video(video_id, local_path)
        QTimer.singleShot(3000, lambda: self.progress_label.setText(""))

    def _host_wait_for_ready(self, video_id):
        """Host uploaded a clip — pause and wait for all users to be ready."""
        if self._player and self._player.player:
            self._player._ignore_remote = True
            self._player.player.pause = True
            self._player.play_btn.setText("▶  Play")
            self._player._ignore_remote = False
        if self._player:
            self._player._set_session_phase(SessionPhase.READY_WAIT, video_id)
        self.progress_label.setText("⏳ Waiting for everyone to download...")

    def _pause_and_report_ready(self, video_id):
        """Pause video and tell server we're ready."""
        if self._player and self._player.player:
            self._player._ignore_remote = True
            self._player.player.pause = True
            self._player.play_btn.setText("▶  Play")
            self._player._ignore_remote = False
        self.progress_label.setText("⏳ Waiting for everyone...")
        if self.session_client and self.session_client.is_connected:
            self.session_client.send_ready(video_id)

    def _on_prepare_video(self, video_id, filename, username):
        """Server says a new video is coming — stream it directly from the server."""
        if self._player:
            self._player._set_session_phase(SessionPhase.DOWNLOADING, video_id)
        self.add_activity(f"🎬 {username} shared {filename}")
        self.now_playing_label.setText(f"▶ {filename}")

        # Try to stream directly from server URL (instant start)
        stream_url = self.session_client.get_stream_url(video_id) if self.session_client else None
        local_path = self.session_client.get_local_video_path(video_id) if self.session_client else None
        source = local_path or stream_url

        if source and self._player:
            self.progress_label.setText("▶ Loading stream...")
            self._player._load_session_video(source)
            self._player._set_session_phase(SessionPhase.READY_WAIT, video_id)
            QTimer.singleShot(100, lambda: self._pause_and_report_ready(video_id))
            # Background download deferred to _on_all_ready to avoid bandwidth
            # contention between mpv streaming and HTTP download
        else:
            # No stream URL and no local path — fall back to full download
            self.progress_label.setText(f"⬇ Downloading from {username}...")
            if self.session_client:
                self.session_client.download_video(video_id)

    def _on_all_ready(self, video_id, uploaded_by=""):
        """Everyone is ready — start playback from the beginning."""
        # Validate this all_ready is for our current phase (ignore stale signals)
        if self._player and self._player._phase_video_id is not None and self._player._phase_video_id != video_id:
            return
        self.add_activity("✅ All synced — playing!")
        self.progress_label.setText("▶ Playing!")
        QTimer.singleShot(2000, lambda: self.progress_label.setText(""))
        if self._player and self._player.player:
            self._player._set_session_phase(SessionPhase.IDLE)
            self._player._operation_status = ""  # Clear persistent status
            # Check if WE uploaded this clip — don't mark as remote if so
            own_id = self.session_client.user_id if self.session_client else None
            self._player._playing_remote_clip = (uploaded_by != own_id)
            # If the video isn't currently loaded (e.g. queue item), load it first
            local_path = self.session_client.get_local_video_path(video_id) if self.session_client else None
            stream_url = self.session_client.get_stream_url(video_id) if self.session_client else None
            source = local_path or stream_url
            cur = self._player.current_video or ""
            cur_matches = (local_path and os.path.normpath(local_path) == os.path.normpath(cur)) or \
                          (stream_url and cur == stream_url)
            if source and not cur_matches:
                self._player._play_session_video(video_id, source)
            else:
                self._player._ignore_remote = True
                self._player.player.seek(0, reference='absolute')
                self._player.player.pause = False
                self._player.play_btn.setText("⏸  Pause")
                self._player._apply_current_speed()
                self._player._ignore_remote = False
            # Only start heartbeat for host (non-host _send_position_heartbeat returns early)
            if self._player.is_host_in_session():
                self._player._heartbeat_timer.start()
            # Start prefetch timer (host only, shared pool, >1 user)
            if self._player.is_host_in_session() and self._player._session_shared_pool:
                self._player._prefetch_timer.start()
            # Start background download for local caching (deferred from _on_prepare_video
            # to avoid bandwidth contention with mpv streaming)
            if self.session_client:
                local_path_cached = self.session_client.get_local_video_path(video_id)
                if not local_path_cached:
                    self.session_client.download_video(video_id)

    def _on_ready_progress(self, ready_count, total):
        """Show how many users are ready."""
        self.progress_label.setText(f"⏳ Syncing: {ready_count}/{total} ready")

    def _on_ping_result(self, latency_ms):
        """Update ping display with color-coded latency."""
        if self._player:
            self._player._last_ping_ms = latency_ms
        if latency_ms < 80:
            color = COLORS['accent_green']
            icon = "📶"
        elif latency_ms < 200:
            color = COLORS['accent_orange']
            icon = "📶"
        else:
            color = COLORS['accent_red']
            icon = "📶"
        self.ping_label.setText(f"{icon} Ping: {latency_ms}ms")
        self.ping_label.setStyleSheet(f"color: {color}; font-size: 10px; border: none;")

    def _on_shared_pool_toggled(self, checked):
        """Host toggled the shared random pool."""
        if self.session_client and self.session_client.is_connected:
            self.session_client.send_set_shared_pool(checked)
        if self._player:
            self._player._session_shared_pool = checked
        self.add_activity(f"🎲 Shared pool {'ON' if checked else 'OFF'}")

    def _on_shared_pool_changed(self, enabled, changed_by):
        """Another user (host) toggled the shared pool."""
        self.shared_pool_cb.blockSignals(True)
        self.shared_pool_cb.setChecked(enabled)
        self.shared_pool_cb.blockSignals(False)
        if self._player:
            self._player._session_shared_pool = enabled
        self.add_activity(f"🎲 {changed_by} {'enabled' if enabled else 'disabled'} shared pool")

    def _on_pool_opt_in_toggled(self, checked):
        """User toggled their own pool opt-in."""
        if self.session_client and self.session_client.is_connected:
            clip_count = len(self._player.play_queue) if self._player else 0
            self.session_client.send_pool_opt_in(checked, clip_count)

    def _on_pool_opt_in_changed(self, username, opted_in):
        """Another user changed their pool opt-in status."""
        icon = "🎲" if opted_in else "—"
        self.add_activity(f"{icon} {username} {'joined' if opted_in else 'left'} the clip pool")
        # Update stored user data and refresh the list
        if hasattr(self, '_users_data'):
            for u in self._users_data:
                if u.get("username") == username:
                    u["pool_opted_in"] = opted_in
                    break
            self._update_users_list(self._users_data)

    def _on_random_failed(self, message):
        """Random clip request failed after retries."""
        self.add_activity(f"⚠ {message}")
        self.progress_label.setText(f"⚠ {message}")
        QTimer.singleShot(3000, lambda: self.progress_label.setText(""))

    def cleanup(self):
        if self.session_client:
            self.session_client.disconnect()


# ============================================================================
# Auto-Updater
# ============================================================================

def _parse_version(tag: str) -> tuple:
    """Parse a version tag like 'v1.2.3' or '1.2' into a comparable tuple."""
    tag = tag.strip().lstrip("vV").split("-")[0]  # Strip pre-release suffix
    parts = []
    for p in tag.split("."):
        try:
            parts.append(int(p))
        except ValueError:
            parts.append(0)
    # Pad to at least 3 components for consistent comparison
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


class UpdateSignals(QObject):
    """Thread-safe signals for update checker → UI."""
    update_available = Signal(str, str, str)  # (tag_name, body/notes, download_url)
    no_update = Signal()
    check_failed = Signal()


class UpdateChecker:
    """Checks GitHub releases for a newer version in a background thread."""

    def __init__(self, config_manager: ConfigManager):
        self.signals = UpdateSignals()
        self._config = config_manager

    def check(self):
        """Start the update check in a background thread (non-blocking)."""
        threading.Thread(target=self._check_thread, daemon=True).start()

    def _check_thread(self):
        import urllib.request
        import urllib.error
        try:
            url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
            req = urllib.request.Request(url, headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "RandomClipPlayer-UpdateCheck",
            })
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode())

            tag = data.get("tag_name", "")
            body = data.get("body", "")
            assets = data.get("assets", [])
            download_url = ""
            for asset in assets:
                name = asset.get("name", "").lower()
                if name.endswith(".exe"):
                    download_url = asset.get("browser_download_url", "")
                    break
            if not download_url:
                # Fallback to html_url so user can download manually
                download_url = data.get("html_url", "")

            remote_ver = _parse_version(tag)
            local_ver = _parse_version(VERSION)

            if remote_ver <= local_ver:
                self.signals.no_update.emit()
                return

            # Check if user explicitly skipped this version
            skipped = self._config.get("skipped_version") or ""
            if skipped and _parse_version(skipped) >= remote_ver:
                self.signals.no_update.emit()
                return

            self.signals.update_available.emit(tag, body, download_url)

        except Exception:
            self.signals.check_failed.emit()


class UpdateDialog(QDialog):
    """Dialog shown when a new version is available."""

    def __init__(self, tag: str, notes: str, download_url: str, config_manager: ConfigManager, parent=None):
        super().__init__(parent)
        self._tag = tag
        self._notes = notes
        self._download_url = download_url
        self._config = config_manager
        self._is_exe = "__compiled__" in globals() or getattr(sys, "frozen", False)

        self.setWindowTitle("Update verfügbar")
        self.setMinimumSize(480, 360)
        self._build_ui()

    def _build_ui(self):
        layout = QVBoxLayout(self)

        header = QLabel(f"<b>Update verfügbar: {VERSION} → {self._tag}</b>")
        header.setStyleSheet(f"font-size: 14px; color: {COLORS['text_primary']};")
        layout.addWidget(header)

        notes_view = QTextBrowser()
        notes_view.setMarkdown(self._notes or "*Keine Release-Notes.*")
        notes_view.setOpenExternalLinks(True)
        notes_view.setStyleSheet(
            f"background: {COLORS['bg_dark']}; color: {COLORS['text_primary']}; "
            f"border: 1px solid {COLORS['border']}; padding: 8px;"
        )
        layout.addWidget(notes_view, stretch=1)

        btn_layout = QHBoxLayout()

        if self._is_exe and self._download_url.endswith(".exe"):
            btn_update = QPushButton("Jetzt updaten")
            btn_update.setStyleSheet(
                f"background: {COLORS['accent_green']}; color: white; "
                "padding: 6px 16px; border-radius: 4px; font-weight: bold;"
            )
            btn_update.clicked.connect(self._do_update)
            btn_layout.addWidget(btn_update)
        else:
            btn_open = QPushButton("Auf GitHub öffnen")
            btn_open.setStyleSheet(
                f"background: {COLORS['accent_blue']}; color: white; "
                "padding: 6px 16px; border-radius: 4px; font-weight: bold;"
            )
            btn_open.clicked.connect(self._open_release_page)
            btn_layout.addWidget(btn_open)

        btn_later = QPushButton("Später")
        btn_later.setStyleSheet(
            f"background: {COLORS['bg_light']}; color: {COLORS['text_primary']}; "
            "padding: 6px 16px; border-radius: 4px;"
        )
        btn_later.clicked.connect(self.reject)
        btn_layout.addWidget(btn_later)

        btn_skip = QPushButton("Überspringen")
        btn_skip.setStyleSheet(
            f"background: {COLORS['bg_light']}; color: {COLORS['text_secondary']}; "
            "padding: 6px 12px; border-radius: 4px;"
        )
        btn_skip.clicked.connect(self._skip_version)
        btn_layout.addWidget(btn_skip)

        layout.addLayout(btn_layout)

        self.setStyleSheet(
            f"QDialog {{ background: {COLORS['bg_medium']}; }}"
        )

    def _skip_version(self):
        self._config.set("skipped_version", self._tag)
        self.reject()

    def _open_release_page(self):
        import webbrowser
        url = self._download_url
        if not url.startswith("http"):
            url = f"https://github.com/{GITHUB_REPO}/releases/latest"
        webbrowser.open(url)
        self.accept()

    def _do_update(self):
        """Download the .exe, swap it in, and relaunch."""
        self.setEnabled(False)

        progress = QProgressDialog("Update wird heruntergeladen…", "Abbrechen", 0, 100, self)
        progress.setWindowTitle("Update")
        progress.setMinimumDuration(0)
        progress.setValue(0)
        progress.setStyleSheet(
            f"QProgressDialog {{ background: {COLORS['bg_medium']}; color: {COLORS['text_primary']}; }}"
        )

        import urllib.request
        import urllib.error

        tmp_path = os.path.join(tempfile.gettempdir(), "rdm_update.exe")

        try:
            req = urllib.request.Request(self._download_url, headers={
                "User-Agent": "RandomClipPlayer-Update",
            })
            with urllib.request.urlopen(req, timeout=120) as resp:
                total = int(resp.headers.get("Content-Length", 0))
                received = 0
                with open(tmp_path, "wb") as f:
                    while True:
                        if progress.wasCanceled():
                            try:
                                os.remove(tmp_path)
                            except OSError:
                                pass
                            self.setEnabled(True)
                            return
                        chunk = resp.read(262144)  # 256KB
                        if not chunk:
                            break
                        f.write(chunk)
                        received += len(chunk)
                        if total > 0:
                            progress.setValue(int(received * 100 / total))
                        QApplication.processEvents()

            progress.setValue(100)

            current_exe = sys.executable
            old_exe = current_exe + ".old"

            # Remove any previous .old file
            try:
                if os.path.exists(old_exe):
                    os.remove(old_exe)
            except OSError:
                pass

            try:
                os.rename(current_exe, old_exe)
                shutil.move(tmp_path, current_exe)
            except OSError as e:
                # Rollback
                try:
                    if os.path.exists(old_exe) and not os.path.exists(current_exe):
                        os.rename(old_exe, current_exe)
                except OSError:
                    pass
                QMessageBox.critical(self, "Update fehlgeschlagen", str(e))
                self.setEnabled(True)
                return

            # Launch the updated exe and exit
            DETACHED_PROCESS = 0x00000008
            subprocess.Popen(
                [current_exe],
                creationflags=DETACHED_PROCESS,
                close_fds=True,
            )
            QApplication.quit()

        except Exception as e:
            progress.close()
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            QMessageBox.critical(self, "Update fehlgeschlagen", str(e))
            self.setEnabled(True)


# ============================================================================
# Main Application
# ============================================================================

class VideoPlayer(QMainWindow):
    """Main video player window"""
    
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"Random Clip Player v{VERSION}")
        self.setGeometry(100, 100, 1100, 700)
        self.setMinimumSize(800, 550)
        
        # Initialize Configuration
        self.config_manager = ConfigManager()
        
        self.player = None
        self.player_signals = PlayerSignals()
        self._cached_duration = 0.0
        
        # Folder path from config
        self.clips_folder = self.config_manager.get("clips_folder")
        self.blocked_clips = set(self.config_manager.get("blocked_clips") or [])
        self.liked_clips = set(self.config_manager.get("liked_clips") or [])
        self.video_files = []
        self.current_video = ""
        
        # History tracking
        self.autoplay_enabled = self.config_manager.get("autoplay")
        self.favorites_only = self.config_manager.get("favorites_only") or False
        self.scan_subfolders = self.config_manager.get("scan_subfolders")
        if self.scan_subfolders is None:
            self.scan_subfolders = True
        self.medal_collection_id = self.config_manager.get("medal_collection") or ""
        self.medal_collections = {}  # collection id -> MedalCollection
        self._medal_loading = False
        self.auto_hide_controls = self.config_manager.get("auto_hide_controls") or False
        self.show_advanced_info = self.config_manager.get("show_advanced_info") or False
        self.play_queue = []  # Shuffled list of clips
        self.queue_index = -1  # Current position in shuffled list
        
        # UI state
        self.is_slider_pressed = False
        self._last_volume = self.config_manager.get("volume")
        self._cached_fps = 0  # Cache FPS to avoid repeated property queries
        self._operation_status = ""  # Persistent status during operations (upload, sync, etc.)
        
        # Session (Watch Together) state
        self._session_active = False
        self._ignore_remote = False  # Prevent echo loops
        self._session_panel = None
        self._p2p = None
        self._p2p_panel = None
        self._session_shared_pool = False  # Shared random pool mode
        self._playing_remote_clip = False  # True when current clip came from another user
        self._session_phase = SessionPhase.IDLE
        self._phase_video_id: str | None = None
        self._phase_timeout_timer = QTimer()
        self._phase_timeout_timer.setInterval(60000)
        self._phase_timeout_timer.setSingleShot(True)
        self._phase_timeout_timer.timeout.connect(self._on_phase_timeout)
        self._last_ping_ms = 0             # Latest RTT for heartbeat compensation
        self._heartbeat_timer = QTimer()
        self._heartbeat_timer.setInterval(5000)
        self._heartbeat_timer.timeout.connect(self._send_position_heartbeat)
        self._prefetch_video_id: str | None = None   # video_id of prefetched clip
        self._session_queue: list = []               # Current session video queue
        self._prefetch_timer = QTimer()
        self._prefetch_timer.setInterval(3000)
        self._prefetch_timer.setSingleShot(True)
        self._prefetch_timer.timeout.connect(self._request_prefetch)
        self._is_fullscreen = False            # Fullscreen state
        
        # Setup UI (must come before MPV init so video_frame exists)
        self._setup_ui()
        self._create_menu_bar()
        self.player_signals.medal_collections_loaded.connect(self._on_medal_collections_loaded)
        self._apply_global_styles()

        # MPV instance and player — create AFTER UI is fully styled
        mpv_opts = dict(
            keep_open=True,
            af='scaletempo2',  # Pitch-correct audio at variable playback speeds
            # Network streaming: aggressive caching for instant playback start
            cache='auto',  # Cache network streams only, not local files
            demuxer_max_bytes='150M',        # Buffer up to 150MB ahead
            demuxer_max_back_bytes='50M',    # Keep 50MB behind for seeks
            demuxer_readahead_secs=120,      # Read ahead 120 seconds
            cache_secs=120,                  # Cache 120 seconds of decoded content
        )
        if sys.platform == "darwin":
            # macOS: pass wid as string; let mpv auto-select vo
            mpv_opts["wid"] = str(int(self.video_frame.winId()))
        else:
            mpv_opts["wid"] = int(self.video_frame.winId())
            mpv_opts["vo"] = "gpu"
            mpv_opts["hwdec"] = "auto"
        self.player = mpv.MPV(**mpv_opts)
        self._setup_mpv_callbacks()
        
        # Set initial volume
        self.player.volume = int(self._last_volume or 80)

        self._setup_keyboard_shortcuts()
        
        # Startup mode routing
        startup_mode = self.config_manager.get("startup_mode") or "ask"
        self._viewer_only = False

        if startup_mode == "viewer":
            # Viewer-only: skip folder, open session panel
            self._viewer_only = True
            self.video_label.setText("👀  Viewer mode — join a session to watch")
            QTimer.singleShot(300, self._open_session_for_viewer)
        elif startup_mode == "clips":
            # Clips mode: normal folder check
            self._startup_clips_flow()
        else:
            # "ask" — show startup dialog
            QTimer.singleShot(300, self._show_startup_dialog)
        

        # Auto-hide timer for controls
        self.hide_controls_timer = QTimer(self)
        self.hide_controls_timer.setInterval(2000)  # 2 seconds
        self.hide_controls_timer.setSingleShot(True)
        self.hide_controls_timer.timeout.connect(self._hide_controls)
        
        # Enable mouse tracking for auto-hide
        self.setMouseTracking(True)
        cw = self.centralWidget()
        if cw:
            cw.setMouseTracking(True)

    def _create_menu_bar(self):
        """Create the application menu bar"""
        navbar = self.menuBar()
        assert navbar is not None
        navbar.setStyleSheet(f"""
            QMenuBar {{
                background-color: {COLORS['bg_medium']};
                color: {COLORS['text_primary']};
                border-bottom: 1px solid {COLORS['border']};
            }}
            QMenuBar::item {{
                padding: 8px 12px;
                background-color: transparent;
            }}
            QMenuBar::item:selected {{
                background-color: {COLORS['accent_blue']};
            }}
            QMenu {{
                background-color: {COLORS['bg_medium']};
                color: {COLORS['text_primary']};
                border: 1px solid {COLORS['border']};
            }}
            QMenu::item {{
                padding: 6px 24px;
            }}
            QMenu::item:selected {{
                background-color: {COLORS['accent_blue']};
            }}
        """)
        
        # File Menu
        file_menu = navbar.addMenu("File")
        assert file_menu is not None
        
        open_action = QAction("Open Folder...", self)
        open_action.setShortcut("Ctrl+O")
        open_action.triggered.connect(self.select_folder)
        file_menu.addAction(open_action)

        self.target_folder_action = QAction("Select Target Folder...", self)
        self.target_folder_action.triggered.connect(self.select_target_folder)
        self._update_target_folder_label()
        file_menu.addAction(self.target_folder_action)

        file_menu.addSeparator()

        open_explorer_action = QAction("Open in Explorer", self)
        open_explorer_action.setShortcut("Ctrl+E")
        open_explorer_action.triggered.connect(self.open_current_in_explorer)
        file_menu.addAction(open_explorer_action)

        manage_blocked_action = QAction("Manage Disliked Clips...", self)
        manage_blocked_action.triggered.connect(self.show_blocked_dialog)
        file_menu.addAction(manage_blocked_action)
        
        file_menu.addSeparator()
        
        self.favorites_action = QAction("Show Only Favorites", self)
        self.favorites_action.setCheckable(True)
        self.favorites_action.setChecked(self.favorites_only)
        self.favorites_action.triggered.connect(self.toggle_favorites_only)
        file_menu.addAction(self.favorites_action)

        self.subfolders_action = QAction("Include Subfolders", self)
        self.subfolders_action.setCheckable(True)
        self.subfolders_action.setChecked(self.scan_subfolders)
        self.subfolders_action.triggered.connect(self.toggle_scan_subfolders)
        file_menu.addAction(self.subfolders_action)

        # Medal collection filter — filled once Medal's DB has been read
        self.medal_menu = None
        if MEDAL_AVAILABLE:
            self.medal_menu = file_menu.addMenu("Medal Collection")
            self.medal_menu.menuAction().setVisible(False)
            self.medal_action_group = QActionGroup(self)
            self.medal_action_group.setExclusive(True)

        file_menu.addSeparator()

        rescan_action = QAction("Rescan Clips", self)
        rescan_action.setShortcut("F5")
        rescan_action.triggered.connect(self.rescan_clips)
        file_menu.addAction(rescan_action)

        file_menu.addSeparator()

        exit_action = QAction("Exit", self)
        exit_action.setShortcut("Ctrl+Q")
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)
        
        # Settings Menu
        settings_menu = navbar.addMenu("Settings")
        assert settings_menu is not None
        
        settings_action = QAction("Preferences...", self)
        settings_action.setShortcut("Ctrl+,")
        settings_action.triggered.connect(self.show_settings_dialog)
        settings_menu.addAction(settings_action)
        
        # Session Menu (Watch Together)
        if SESSION_AVAILABLE:
            self._session_dot = "⚫"  # Disconnected
            self._session_menu_label = f"{self._session_dot} Session"
            session_menu = navbar.addMenu(self._session_menu_label)
            assert session_menu is not None
            self._session_menu = session_menu

            self.toggle_session_action = QAction("Toggle Session Panel", self)
            self.toggle_session_action.setShortcut("Ctrl+T")
            self.toggle_session_action.setCheckable(True)
            self.toggle_session_action.triggered.connect(self._toggle_session_panel)
            session_menu.addAction(self.toggle_session_action)

        if P2P_AVAILABLE:
            menu = getattr(self, '_session_menu', None) or navbar.addMenu("Session")
            self.toggle_p2p_action = QAction("Watch Together (P2P)", self)
            self.toggle_p2p_action.setShortcut("Ctrl+Shift+T")
            self.toggle_p2p_action.setCheckable(True)
            self.toggle_p2p_action.triggered.connect(self._toggle_p2p_panel)
            menu.addAction(self.toggle_p2p_action)

    def show_settings_dialog(self):
        """Show the settings dialog"""
        dialog = SettingsDialog(self.config_manager, self)
        if dialog.exec():
            # Reload keybinds after saving
            self._setup_keyboard_shortcuts()
            # Update auto-hide state
            old_auto_hide = self.auto_hide_controls
            self.auto_hide_controls = self.config_manager.get("auto_hide_controls") or False
            self.show_advanced_info = self.config_manager.get("show_advanced_info") or False
            
            if self.auto_hide_controls:
                self.status_label.setText("Auto-hide enabled")
            else:
                # If auto-hide was just disabled, make sure controls are visible!
                self._show_controls()
                if old_auto_hide:
                    self.status_label.setText("Auto-hide disabled")
            QTimer.singleShot(1500, self._update_status_bar)

    def select_folder(self):
        """Open dialog to select clips folder"""
        folder = QFileDialog.getExistingDirectory(self, "Select Clips Folder")
        if folder:
            self.clips_folder = folder
            self.config_manager.set("clips_folder", folder)
            self.scan_folder()
            self._update_status_bar()

    def rescan_clips(self):
        """Re-scan the current clips folder and rebuild the queue"""
        if not self.clips_folder:
            self.status_label.setText("⚠ No clips folder selected")
            return
        self.scan_folder()
        self._update_status_bar()

    def toggle_scan_subfolders(self):
        """Toggle whether subfolders are included in the clip scan"""
        self.scan_subfolders = not self.scan_subfolders
        self.config_manager.set("scan_subfolders", self.scan_subfolders)
        if hasattr(self, "subfolders_action"):
            self.subfolders_action.setChecked(self.scan_subfolders)
        self.scan_folder()
        self._update_status_bar()

    def select_target_folder(self):
        """Open dialog to select the folder that clips are moved to via the move keybind"""
        folder = QFileDialog.getExistingDirectory(self, "Select Target Folder")
        if folder:
            self.config_manager.set("target_folder", folder)
            self._update_target_folder_label()
            self.status_label.setText(f"Target folder set: {os.path.basename(folder)}")
            QTimer.singleShot(2000, self._update_status_bar)

    def _update_target_folder_label(self):
        """Sync the menu item text with the currently configured target folder"""
        if not hasattr(self, "target_folder_action"):
            return
        folder = self.config_manager.get("target_folder") or ""
        if folder:
            self.target_folder_action.setText(f"Select Target Folder: {os.path.basename(folder)}")
        else:
            self.target_folder_action.setText("Select Target Folder...")

    def move_to_target_folder(self):
        """Move the current clip to the configured target folder, then play the next clip"""
        if not self.current_video:
            return
        if self._playing_remote_clip:
            return

        target_folder = self.config_manager.get("target_folder") or ""
        if not target_folder:
            self.status_label.setText("⚠ No target folder set — use File > Select Target Folder")
            QTimer.singleShot(2500, self._update_status_bar)
            return

        if not os.path.isdir(target_folder):
            self.status_label.setText("⚠ Target folder no longer exists")
            QTimer.singleShot(2500, self._update_status_bar)
            return

        filepath = self.current_video
        filename = os.path.basename(filepath)
        dest = os.path.join(target_folder, filename)
        if os.path.exists(dest):
            base, ext = os.path.splitext(filename)
            counter = 1
            while os.path.exists(dest):
                dest = os.path.join(target_folder, f"{base}_{counter}{ext}")
                counter += 1

        try:
            shutil.move(filepath, dest)
        except Exception as e:
            self.status_label.setText(f"⚠ Move failed: {e}")
            QTimer.singleShot(2500, self._update_status_bar)
            return

        # Remove from queue and file list so it won't appear again this session
        self.video_files = [f for f in self.video_files if f != filepath]
        self.play_queue = [f for f in self.play_queue if f != filepath]
        # play_random_clip() increments before reading, so compensate for the removed entry
        self.queue_index -= 1
        self.liked_clips.discard(filepath)
        self.config_manager.set("liked_clips", list(self.liked_clips))

        self.status_label.setText(f"Moved to {os.path.basename(target_folder)}: {filename}")
        self._update_clip_counter()
        self.play_random_clip()

    def _show_startup_dialog(self):
        """Show the startup mode selection dialog."""
        dlg = StartupDialog(self)
        if dlg.exec() and dlg.chosen_mode:
            if dlg.remember_cb.isChecked():
                self.config_manager.set("startup_mode", dlg.chosen_mode)
            if dlg.chosen_mode == "viewer":
                self._viewer_only = True
                self.video_label.setText("👀  Viewer mode — join a session to watch")
                self._open_session_for_viewer()
            else:
                self._startup_clips_flow()
        else:
            # Dialog closed without choice — fall back to clips flow
            self._startup_clips_flow()

    def _startup_clips_flow(self):
        """Normal startup: check clips folder, prompt if missing."""
        if not self.clips_folder or not os.path.exists(self.clips_folder):
            self.video_label.setText("⚠  Please select a clips folder to begin")
            QTimer.singleShot(200, self.select_folder)
        else:
            self.scan_folder()
            self._update_status_bar()

    def _open_session_for_viewer(self):
        """Open and show the session panel for viewer-only users."""
        if self._session_panel:
            self._session_panel.setVisible(True)
            self._session_active = True
            if hasattr(self, 'toggle_session_action'):
                self.toggle_session_action.setChecked(True)

    def show_blocked_dialog(self):
        """Show dialog to manage blocked clips"""
        restore_map = self.config_manager.get("restore_map") or {}
        dialog = BlockedListDialog(self.blocked_clips, restore_map, self)
        if dialog.exec():
            # Handle "Delete All Disliked" action
            if dialog.delete_all_requested:
                self._delete_all_disliked()
                return
            removed = dialog.get_removed_clips()
            if removed:
                self.blocked_clips -= removed
                self.config_manager.set("blocked_clips", list(self.blocked_clips))
                # Restore any trashed clips
                restore_map = self.config_manager.get("restore_map") or {}
                restored_count = 0
                for clip_path in removed:
                    # Find matching entry in restore_map by original path
                    trash_key = None
                    for key, original in restore_map.items():
                        if original == clip_path:
                            trash_key = key
                            break
                    if trash_key:
                        # Try to restore from .trash
                        clips_dir = os.path.dirname(clip_path)
                        trash_path = os.path.join(clips_dir, ".trash", trash_key)
                        if os.path.exists(trash_path):
                            try:
                                shutil.move(trash_path, clip_path)
                                restored_count += 1
                            except Exception:
                                pass
                        del restore_map[trash_key]
                if restore_map != (self.config_manager.get("restore_map") or {}):
                    self.config_manager.set("restore_map", restore_map)
                msg = f"✅ Unblocked {len(removed)} clips"
                if restored_count:
                    msg += f" ({restored_count} restored from trash)"
                self.video_label.setText(msg)
                QTimer.singleShot(2000, lambda: self._update_status_bar() if not self.current_video else None)

    def _delete_all_disliked(self):
        """Permanently delete all disliked clips from disk."""
        restore_map = self.config_manager.get("restore_map") or {}
        deleted = 0
        errors = 0

        for clip_path in list(self.blocked_clips):
            # Check if the clip was trashed (moved to .trash)
            trash_key = None
            for key, original in restore_map.items():
                if original == clip_path:
                    trash_key = key
                    break

            if trash_key:
                # Delete from .trash folder
                clips_dir = os.path.dirname(clip_path)
                trash_path = os.path.join(clips_dir, ".trash", trash_key)
                if os.path.exists(trash_path):
                    try:
                        os.remove(trash_path)
                        deleted += 1
                    except Exception:
                        errors += 1
                del restore_map[trash_key]
            else:
                # Delete original file directly (blacklisted but not trashed)
                if os.path.exists(clip_path):
                    try:
                        os.remove(clip_path)
                        deleted += 1
                    except Exception:
                        errors += 1

        # Clear blocked list and restore map
        self.blocked_clips.clear()
        self.config_manager.set("blocked_clips", [])
        self.config_manager.set("restore_map", {})

        msg = f"🗑 Permanently deleted {deleted} clips"
        if errors:
            msg += f" ({errors} failed)"
        self.video_label.setText(msg)
        QTimer.singleShot(3000, self._update_status_bar)
        self._refresh_queue()

    def _setup_ui(self):
        """Initialize all UI components"""
        central_widget = QWidget(self)
        self.setCentralWidget(central_widget)
        
        # Top-level horizontal layout: [main content | session panel]
        top_layout = QHBoxLayout(central_widget)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.setSpacing(0)
        
        # Main content container
        main_container = QWidget()
        main_layout = QVBoxLayout(main_container)
        main_layout.setContentsMargins(12, 10, 12, 10)
        main_layout.setSpacing(6)
        
        # Video container
        video_container = QFrame()
        video_container.setStyleSheet(f"""
            QFrame {{
                background-color: #000000;
                border: 1px solid {COLORS['border']};
                border-radius: 6px;
            }}
        """)
        video_layout = QVBoxLayout(video_container)
        video_layout.setContentsMargins(1, 1, 1, 1)
        
        self.video_frame = QFrame()
        self.video_frame.setStyleSheet("background-color: #000000; border-radius: 4px;")
        self.video_frame.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.video_frame.installEventFilter(self)  # Catch double-click for fullscreen
        video_layout.addWidget(self.video_frame)

        # Transfer overlay (sits on top of video container)
        self._transfer_overlay = TransferOverlay(video_container)
        
        main_layout.addWidget(video_container, stretch=1)
        
        # Info bar (filename left, status right)
        info_layout = QHBoxLayout()
        info_layout.setContentsMargins(2, 2, 2, 2)
        info_layout.setSpacing(8)
        
        self.video_label = QLabel("Ready — Press Space to start")
        self.video_label.setStyleSheet(f"color: {COLORS['text_secondary']}; font-size: 12px;")
        
        self.status_label = QLabel("")
        self.status_label.setStyleSheet(f"color: {COLORS['text_muted']}; font-size: 11px;")
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignRight)
        
        info_layout.addWidget(self.video_label, stretch=1)
        info_layout.addWidget(self.status_label)
        main_layout.addLayout(info_layout)
        
        # Progress bar section
        progress_layout = QHBoxLayout()
        progress_layout.setSpacing(8)
        progress_layout.setContentsMargins(0, 0, 0, 0)
        
        self.time_label = QLabel("0:00")
        self.time_label.setStyleSheet(f"color: {COLORS['text_primary']}; font-size: 11px; font-family: 'Consolas', monospace;")
        self.time_label.setFixedWidth(40)
        self.time_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        
        self.time_slider = ClickableSlider(Qt.Orientation.Horizontal)
        self.time_slider.setRange(0, 1000)
        self.time_slider.sliderMoved.connect(self._on_slider_moved)
        self.time_slider.sliderPressed.connect(self._slider_pressed)
        self.time_slider.sliderReleased.connect(self._slider_released)
        
        self.duration_label = QLabel("0:00")
        self.duration_label.setStyleSheet(f"color: {COLORS['text_muted']}; font-size: 11px; font-family: 'Consolas', monospace;")
        self.duration_label.setFixedWidth(40)
        
        progress_layout.addWidget(self.time_label)
        progress_layout.addWidget(self.time_slider, stretch=1)
        progress_layout.addWidget(self.duration_label)
        main_layout.addLayout(progress_layout)
        
        # ==========================================
        # Main Controls Row (in container for auto-hide)
        # ==========================================
        self.controls_container = QWidget()
        container_layout = QHBoxLayout(self.controls_container)
        container_layout.setSpacing(0)
        container_layout.setContentsMargins(0, 4, 0, 0)
        
        # Draggable button bar
        self.button_bar = DraggableButtonBar(self.config_manager, self)
        
        # Previous clip
        self.prev_clip_btn = StyledButton("⏮ Prev", 'secondary')
        self.prev_clip_btn.setMinimumSize(75, 36)
        self.prev_clip_btn.clicked.connect(self.play_previous_clip)
        self.prev_clip_btn.setEnabled(False)
        self.prev_clip_btn.setToolTip("Previous (Backspace)")
        self.button_bar.add_widget(self.prev_clip_btn, "prev", stretch=1)
        
        # Skip back
        self.skip_back_btn = StyledButton("−10s")
        self.skip_back_btn.setMinimumSize(50, 36)
        self.skip_back_btn.clicked.connect(lambda: self._skip(-10000))
        self.skip_back_btn.setToolTip("Skip back (←)")
        self.button_bar.add_widget(self.skip_back_btn, "skip_back", stretch=1)
        
        # Play/Pause
        self.play_btn = StyledButton("▶ Play")
        self.play_btn.setMinimumSize(80, 36)
        self.play_btn.clicked.connect(self._toggle_play_pause)
        self.play_btn.setToolTip("Play/Pause (P)")
        self.button_bar.add_widget(self.play_btn, "play", stretch=1)
        
        # Skip forward
        self.skip_fwd_btn = StyledButton("+10s")
        self.skip_fwd_btn.setMinimumSize(50, 36)
        self.skip_fwd_btn.clicked.connect(lambda: self._skip(10000))
        self.skip_fwd_btn.setToolTip("Skip forward (→)")
        self.button_bar.add_widget(self.skip_fwd_btn, "skip_fwd", stretch=1)
        
        self.button_bar.add_spacing(8)
        
        # ★ RANDOM CLIP - PRIMARY ACTION ★
        self.random_btn = StyledButton("🎲 Random Clip", 'primary')
        self.random_btn.setMinimumSize(130, 40)
        self.random_btn.clicked.connect(self.play_random_clip)
        self.random_btn.setToolTip("Next random clip (Space)")
        self.button_bar.add_widget(self.random_btn, "random", stretch=3)
        
        self.button_bar.add_spacing(8)
        
        # Like/Dislike
        self.like_btn = StyledButton("👍")
        self.like_btn.setMinimumSize(40, 36)
        self.like_btn.clicked.connect(self.toggle_like)
        self.like_btn.setToolTip("Like (L)")
        self.like_btn.setEnabled(False)
        self.button_bar.add_widget(self.like_btn, "like", stretch=1)
        
        self.block_btn = StyledButton("👎")
        self.block_btn.setMinimumSize(40, 36)
        self.block_btn.clicked.connect(self.block_current_clip)
        self.block_btn.setToolTip("Dislike & Block (Del)")
        self.block_btn.setEnabled(False)
        self.button_bar.add_widget(self.block_btn, "block", stretch=1)
        
        self.button_bar.add_spacing(8)
        
        # Settings toggles
        self.autoplay_btn = StyledButton("Auto", 'toggle')
        self.autoplay_btn.setMinimumSize(50, 36)
        self.autoplay_btn.setCheckable(True)
        self.autoplay_btn.setChecked(bool(self.autoplay_enabled))
        self.autoplay_btn.clicked.connect(self.toggle_autoplay)
        self.autoplay_btn.setToolTip("Autoplay (A)")
        self.button_bar.add_widget(self.autoplay_btn, "autoplay", stretch=1)
        
        self.slow_mo_btn = SpeedButton("1.0x")
        self.slow_mo_btn.setMinimumSize(50, 36)
        self.slow_mo_btn.setCheckable(True)
        self.slow_mo_btn.clicked.connect(self._toggle_slow_motion)
        self.slow_mo_btn.speed_changed = self._set_playback_speed
        self.slow_mo_btn.setToolTip("Speed (S) — Scroll to change")
        self.button_bar.add_widget(self.slow_mo_btn, "speed", stretch=1)
        
        # Restore saved button order
        saved_order = self.config_manager.get("button_order")
        if saved_order:
            self.button_bar.restore_order(saved_order)
        
        container_layout.addWidget(self.button_bar, stretch=1)
        
        container_layout.addSpacing(8)
        
        # Fixed widgets (not draggable) - Volume section
        volume_widget = QWidget()
        volume_layout = QHBoxLayout(volume_widget)
        volume_layout.setContentsMargins(0, 0, 0, 0)
        volume_layout.setSpacing(4)
        
        self.volume_icon = QLabel("🔊")
        self.volume_icon.setFixedWidth(16)
        volume_layout.addWidget(self.volume_icon)
        
        self.volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(int(self._last_volume or 80))
        self.volume_slider.setMinimumWidth(50)
        self.volume_slider.setMaximumWidth(80)
        self.volume_slider.valueChanged.connect(self._set_volume)
        self.volume_slider.setToolTip("Volume (↑/↓)")
        volume_layout.addWidget(self.volume_slider)
        
        self.volume_label = QLabel(f"{self._last_volume}%")
        self.volume_label.setStyleSheet(f"color: {COLORS['text_muted']}; font-size: 10px;")
        self.volume_label.setFixedWidth(30)
        volume_layout.addWidget(self.volume_label)
        
        # Clip Counter
        self.clip_counter = QLabel("0 / 0")
        self.clip_counter.setStyleSheet(f"color: {COLORS['text_primary']}; font-size: 11px; font-weight: bold;")
        self.clip_counter.setMinimumWidth(70)
        self.clip_counter.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.clip_counter.setToolTip("Position / Total clips")
        volume_layout.addWidget(self.clip_counter)
        
        container_layout.addWidget(volume_widget)
        
        main_layout.addWidget(self.controls_container)
        
        # Add main content to top layout
        top_layout.addWidget(main_container, stretch=1)
        
        # Session panel (hidden by default)
        if SESSION_AVAILABLE:
            self._session_panel = SessionPanel(self.config_manager, self)
            self._session_panel.setVisible(False)
            top_layout.addWidget(self._session_panel)

        # Watch Together P2P panel (hidden by default)
        if P2P_AVAILABLE:
            self._p2p = P2PController(self, self.config_manager)
            self._p2p_panel = P2PPanel(self._p2p, self.config_manager, COLORS, self)
            self._p2p_panel.setVisible(False)
            top_layout.addWidget(self._p2p_panel)

    def _apply_global_styles(self):
        """Apply global application styles"""
        self.setStyleSheet(f"""
            QMainWindow {{
                background-color: {COLORS['bg_dark']};
            }}
            QWidget {{
                background-color: transparent;
                color: {COLORS['text_primary']};
                font-family: 'Segoe UI', sans-serif;
            }}
            QMainWindow > QWidget {{
                background-color: {COLORS['bg_dark']};
            }}
            QToolTip {{
                background-color: {COLORS['bg_light']};
                color: {COLORS['text_primary']};
                border: 1px solid {COLORS['border']};
                border-radius: 6px;
                padding: 8px 12px;
                font-size: 12px;
            }}
            QSlider::groove:horizontal {{
                height: 6px;
                background: {COLORS['bg_light']};
                border-radius: 3px;
            }}
            QSlider::handle:horizontal {{
                background: {COLORS['text_primary']};
                border: none;
                width: 14px;
                height: 14px;
                margin: -4px 0;
                border-radius: 7px;
            }}
            QSlider::handle:horizontal:hover {{
                background: {COLORS['accent_green']};
            }}
            QSlider::sub-page:horizontal {{
                background: {COLORS['accent_green']};
                border-radius: 3px;
            }}
        """)

    def _setup_keyboard_shortcuts(self):
        """Configure keyboard shortcuts from config"""
        # Clear existing shortcuts
        if hasattr(self, '_shortcuts'):
            for shortcut in self._shortcuts:
                shortcut.setEnabled(False)
                shortcut.deleteLater()
        self._shortcuts = []
        
        # Key name to Qt key mapping
        key_map = {
            "Space": Qt.Key.Key_Space, "Return": Qt.Key.Key_Return, "Escape": Qt.Key.Key_Escape,
            "Backspace": Qt.Key.Key_Backspace, "Delete": Qt.Key.Key_Delete, "Tab": Qt.Key.Key_Tab,
            "Left": Qt.Key.Key_Left, "Right": Qt.Key.Key_Right, "Up": Qt.Key.Key_Up, "Down": Qt.Key.Key_Down,
            "Period": Qt.Key.Key_Period, "Comma": Qt.Key.Key_Comma,
            "Home": Qt.Key.Key_Home, "End": Qt.Key.Key_End, "PageUp": Qt.Key.Key_PageUp, "PageDown": Qt.Key.Key_PageDown,
        }
        # Add letter keys A-Z
        for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            key_map[c] = getattr(Qt.Key, f"Key_{c}")
        # Add number keys 0-9
        for n in "0123456789":
            key_map[n] = getattr(Qt.Key, f"Key_{n}")
        # Add function keys F1-F12
        for i in range(1, 13):
            key_map[f"F{i}"] = getattr(Qt.Key, f"Key_F{i}")
        
        # Action name to callback mapping
        action_map = {
            "play_random": self.play_random_clip,
            "play_pause": self._toggle_play_pause,
            "toggle_speed": self._toggle_slow_motion_keyboard,
            "skip_back": lambda: self._skip(-10000),
            "skip_forward": lambda: self._skip(10000),
            "previous_clip": self.play_previous_clip,
            "volume_up": lambda: self.volume_slider.setValue(min(100, self.volume_slider.value() + 5)),
            "volume_down": lambda: self.volume_slider.setValue(max(0, self.volume_slider.value() - 5)),
            "mute": self._toggle_mute,
            "stop": self._stop,
            "reshuffle": self._reset_cycle,
            "block_clip": self.block_current_clip,
            "like_clip": self.toggle_like,
            "open_explorer": self.open_current_in_explorer,
            "toggle_autoplay": self.toggle_autoplay,
            "frame_forward": self._frame_step_forward,
            "frame_backward": self._frame_step_backward,
            "move_to_folder": self.move_to_target_folder,
        }
        
        # Get keybinds from config
        keybinds = self.config_manager.get("keybinds") or {}
        
        for action_name, callback in action_map.items():
            key_name = keybinds.get(action_name, "")
            if key_name and key_name in key_map:
                shortcut = QShortcut(QKeySequence(key_map[key_name]), self)
                shortcut.activated.connect(callback)
                self._shortcuts.append(shortcut)

        # F11 — fullscreen toggle (hardcoded, not configurable)
        fs_shortcut = QShortcut(QKeySequence(Qt.Key.Key_F11), self)
        fs_shortcut.activated.connect(self._toggle_fullscreen)
        self._shortcuts.append(fs_shortcut)

    # ========================================================================
    # Folder and Clip Management
    # ========================================================================

    def scan_folder(self):
        """Scan the clips folder for video files"""
        self.video_files = []
        
        if not self.clips_folder or not os.path.exists(self.clips_folder):
            self.video_label.setText(f"⚠  Folder not found: {self.clips_folder}")
            self.video_label.setStyleSheet(f"color: {COLORS['accent_red']}; font-size: 13px; padding: 6px 4px;")
            return
            
        folder = Path(self.clips_folder)
        iterator = folder.rglob("*") if self.scan_subfolders else folder.iterdir()
        for file in iterator:
            if file.is_file() and file.suffix.lower() in VIDEO_EXTENSIONS:
                self.video_files.append(str(file))
        
        # Prepare shuffled queue
        self._refresh_queue()
        self._load_medal_collections_async()

        count = len(self.video_files)
        self.video_label.setText(f"📁  Found {count:,} clips — Ready to play")
        self.video_label.setStyleSheet(f"color: {COLORS['text_secondary']}; font-size: 13px; padding: 6px 4px;")
        self._update_clip_counter()

    def _refresh_queue(self):
        """Create a new shuffled queue of available clips"""
        available_clips = [
            f for f in self.video_files 
            if f not in self.blocked_clips
        ]
        
        # Filter by favorites if enabled
        if self.favorites_only:
            available_clips = [f for f in available_clips if f in self.liked_clips]

        # Filter by Medal collection if one is selected (and known)
        collection = self.medal_collections.get(self.medal_collection_id) if self.medal_collection_id else None
        if collection is not None:
            normalize = medal_collections.normalize_path
            available_clips = [f for f in available_clips if normalize(f) in collection.paths]

        if not available_clips:
            self.play_queue = []
            self.queue_index = -1
            return

        random.shuffle(available_clips)
        self.play_queue = available_clips
        self.queue_index = -1

    def _update_navigation_state(self):
        """Update state of navigation and rating buttons"""
        self.prev_clip_btn.setEnabled(self.queue_index > 0)
        
        has_video = bool(self.current_video)
        in_session = self._get_session_client() is not None

        # Disable like/dislike in session mode for remote clips only
        self.block_btn.setEnabled(has_video and not self._playing_remote_clip)
        dislike_action = self.config_manager.get("dislike_action") or "blacklist"
        self.block_btn.setToolTip("Dislike & Trash (Del)" if dislike_action == "trash" else "Dislike & Block (Del)")
        self.like_btn.setEnabled(has_video and not self._playing_remote_clip)
        
        # Update Like button visual state (green when liked)
        if has_video and self.current_video in self.liked_clips:
            self.like_btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {COLORS['accent_green']};
                    color: {COLORS['text_primary']};
                    font-size: 14px;
                    border: none;
                    border-radius: 4px;
                }}
            """)
        else:
            self.like_btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {COLORS['bg_light']};
                    color: {COLORS['text_muted']};
                    font-size: 14px;
                    border: 1px solid {COLORS['border']};
                    border-radius: 4px;
                }}
                QPushButton:hover {{
                    background-color: {COLORS['bg_medium']};
                    border-color: {COLORS['accent_green']};
                    color: {COLORS['accent_green']};
                }}
                QPushButton:disabled {{
                    background-color: {COLORS['bg_medium']};
                    color: {COLORS['text_muted']};
                }}
            """)
        
        self._update_clip_counter()
        self._update_status_bar()

    def play_random_clip(self):
        """Play next random clip from shuffled queue"""
        if self._p2p_active():
            self._p2p.user_next()
            return
        # Block if session is busy with another clip-change
        if self._session_phase != SessionPhase.IDLE:
            self._operation_status = f"⏳ {self._session_phase.value} in progress..."
            self.status_label.setText(self._operation_status)
            return

        self._playing_remote_clip = False

        client = self._get_session_client()
        if DEBUG_MODE:
            logging.getLogger("rdm").debug(f"play_random_clip: queue_len={len(self.play_queue)}, idx={self.queue_index}, shared_pool={self._session_shared_pool}, in_session={client is not None}")

        # Session queue takes priority (like Spotify queue)
        if client and client.is_host and self._session_queue:
            client.send_queue_play_next()
            self.status_label.setText("⏭ Playing next from queue...")
            return

        # In session with shared pool: ask server to pick a random user
        if client and self._session_shared_pool:
            # Use prefetched video if available (already uploaded + downloaded by all)
            if self._prefetch_video_id:
                vid = self._prefetch_video_id
                self._prefetch_video_id = None
                self._prefetch_timer.stop()
                self._set_session_phase(SessionPhase.DOWNLOADING, vid)
                client.send_play_video(vid)
                self.status_label.setText("⚡ Playing prefetched clip...")
                return
            client.send_request_random()
            self.status_label.setText("🎲 Requesting random clip from pool...")
            return

        if not self.play_queue:
            self._refresh_queue()
            if not self.play_queue:
                self.video_label.setText("⚠  No playable clips found (check blocked list)")
                self.video_label.setStyleSheet(f"color: {COLORS['accent_orange']}; font-size: 13px; padding: 6px 4px;")
                return

        # Advance index
        self.queue_index += 1
        if self.queue_index >= len(self.play_queue):
            self.video_label.setText("🔄  All clips played! Reshuffling...")
            random.shuffle(self.play_queue)
            self.queue_index = 0

        self.current_video = self.play_queue[self.queue_index]
        self._update_navigation_state()

        # In session mode: DON'T play locally — upload first, wait for all_ready
        if client:
            filename = os.path.basename(self.current_video)
            self.video_label.setText(f"⏳ Uploading: {filename}")
            self.video_label.setStyleSheet(f"color: {COLORS['accent_orange']}; font-size: 13px; padding: 6px 4px;")
            self._operation_status = "⏳ Syncing with session..."
            self.status_label.setText(self._operation_status)
            self._session_auto_share()
            return

        # Not in session — play locally immediately
        self._operation_status = ""  # Clear operation status for local playback
        self._play_video(self.current_video)

    def play_previous_clip(self):
        """Navigate to the previous clip in queue"""
        if self._p2p_active():
            self.status_label.setText("Zurück geht in der gemeinsamen Runde nicht")
            return
        if self._session_phase != SessionPhase.IDLE:
            self._operation_status = f"⏳ {self._session_phase.value} in progress..."
            self.status_label.setText(self._operation_status)
            return
        self._playing_remote_clip = False
        self._prefetch_video_id = None
        self._prefetch_timer.stop()
        if self.queue_index > 0:
            self.queue_index -= 1
            self.current_video = self.play_queue[self.queue_index]
            self._update_navigation_state()

            # In session mode: upload first, don't play locally
            client = self._get_session_client()
            if client:
                filename = os.path.basename(self.current_video)
                self.video_label.setText(f"⏳ Uploading: {filename}")
                self._operation_status = "⏳ Syncing with session..."
                self.status_label.setText(self._operation_status)
                self._session_auto_share()
                return

            # Not in session — play locally
            self._operation_status = ""
            self._play_video(self.current_video)

    def toggle_autoplay(self):
        self.autoplay_enabled = self.autoplay_btn.isChecked()
        self.config_manager.set("autoplay", self.autoplay_enabled)
        state = "enabled" if self.autoplay_enabled else "disabled"
        self.status_label.setText(f"Autoplay {state}")
        QTimer.singleShot(1500, self._update_status_bar)

    def toggle_favorites_only(self):
        """Toggle favorites-only mode"""
        self.favorites_only = self.favorites_action.isChecked()
        self.config_manager.set("favorites_only", self.favorites_only)
        self._refresh_queue()
        self._update_clip_counter()
        
        if self.favorites_only:
            if not self.play_queue:
                self.video_label.setText("⭐ No favorites yet! Like some clips first (L)")
                self.video_label.setStyleSheet(f"color: {COLORS['accent_orange']}; font-size: 13px;")
            else:
                self.video_label.setText(f"⭐ Favorites mode: {len(self.play_queue)} clips")
            self.status_label.setText("Favorites ON")
        else:
            self.video_label.setText(f"📁  {len(self.play_queue)} clips ready")
            self.status_label.setText("Showing all clips")
        
        QTimer.singleShot(2000, self._update_status_bar)

    # ---------------------------------------------------------------- Medal

    def _load_medal_collections_async(self):
        """Read Medal's collections in a background thread (result via signal)."""
        if not MEDAL_AVAILABLE or self._medal_loading:
            return
        self._medal_loading = True

        def worker():
            try:
                result = medal_collections.load_collections()
            except Exception as e:  # load_collections already guards; belt and braces
                logging.warning(f"Medal collections load failed: {e}")
                result = []
            self.player_signals.medal_collections_loaded.emit(result)

        threading.Thread(target=worker, daemon=True, name="medal-collections").start()

    def _on_medal_collections_loaded(self, collections):
        """Main thread: store collections, rebuild menu, re-apply filter."""
        self._medal_loading = False
        old_paths = None
        old = self.medal_collections.get(self.medal_collection_id)
        if old is not None:
            old_paths = old.paths
        self.medal_collections = {c.id: c for c in collections}
        self._rebuild_medal_menu()

        new = self.medal_collections.get(self.medal_collection_id)
        new_paths = new.paths if new is not None else None
        # Only reshuffle if the active filter's clip set actually changed
        if self.medal_collection_id and new_paths != old_paths:
            self._refresh_queue()
            self._update_clip_counter()
            self._update_status_bar()
            if new is not None:
                self.video_label.setText(f"🏷  Medal: {new.name} — {len(self.play_queue)} clips")

    def _rebuild_medal_menu(self):
        if self.medal_menu is None:
            return
        for action in self.medal_action_group.actions():
            self.medal_action_group.removeAction(action)
        self.medal_menu.clear()
        if not self.medal_collections:
            self.medal_menu.menuAction().setVisible(False)
            return

        def add(label, cid):
            action = QAction(label, self)
            action.setCheckable(True)
            action.setChecked(cid == self.medal_collection_id)
            action.triggered.connect(lambda _checked=False, c=cid: self.set_medal_collection(c))
            self.medal_action_group.addAction(action)
            self.medal_menu.addAction(action)

        add("All Clips", "")
        self.medal_menu.addSeparator()
        for c in self.medal_collections.values():
            add(f"{c.name}  ({len(c.paths)})", c.id)
        if self.medal_collection_id not in self.medal_collections:
            # Selected collection no longer exists in Medal: show all
            self.medal_action_group.actions()[0].setChecked(True)
        self.medal_menu.menuAction().setVisible(True)

    def set_medal_collection(self, collection_id: str):
        """Only play clips from the given Medal collection ("" = all)."""
        self.medal_collection_id = collection_id
        self.config_manager.set("medal_collection", collection_id)
        self._refresh_queue()
        self._update_clip_counter()

        collection = self.medal_collections.get(collection_id)
        if collection is None:
            self.video_label.setText(f"📁  {len(self.play_queue)} clips ready")
            self.video_label.setStyleSheet(f"color: {COLORS['text_secondary']}; font-size: 13px; padding: 6px 4px;")
            self.status_label.setText("Medal filter off")
        elif not self.play_queue:
            self.video_label.setText(f"🏷  No clips from '{collection.name}' in this folder")
            self.video_label.setStyleSheet(f"color: {COLORS['accent_orange']}; font-size: 13px;")
            self.status_label.setText(f"Medal: {collection.name}")
        else:
            self.video_label.setText(f"🏷  Medal: {collection.name} — {len(self.play_queue)} clips")
            self.video_label.setStyleSheet(f"color: {COLORS['text_secondary']}; font-size: 13px; padding: 6px 4px;")
            self.status_label.setText(f"Medal: {collection.name}")
        QTimer.singleShot(2000, self._update_status_bar)

    def open_current_in_explorer(self):
        """Open the folder containing the current clip"""
        if self.current_video and os.path.exists(self.current_video):
            try:
                if sys.platform == 'win32':
                    ctypes.windll.shell32.ShellExecuteW(
                        None, "open", "explorer.exe", f'/select,"{self.current_video}"', None, 1
                    )
                elif sys.platform == 'darwin':
                    subprocess.Popen(['open', '-R', self.current_video])
                else:
                    subprocess.Popen(['xdg-open', os.path.dirname(self.current_video)])
            except Exception as e:
                self.status_label.setText("⚠ Failed to open file manager")
                logging.getLogger("rdm").warning(f"File manager error: {e}")

    def toggle_like(self):
        """Toggle like status for current clip"""
        if not self.current_video:
            return
            
        if self.current_video in self.liked_clips:
            self.liked_clips.remove(self.current_video)
            self.status_label.setText("💔 Like removed")
        else:
            self.liked_clips.add(self.current_video)
            self.status_label.setText("♥ Liked!")
            
        self.config_manager.set("liked_clips", list(self.liked_clips))
        self._update_navigation_state()
        QTimer.singleShot(1500, self._update_status_bar)

    def block_current_clip(self):
        """Add current clip to blocked list (or trash) and skip to next"""
        if not self.current_video:
            return
        if self._playing_remote_clip:
            return
            
        dislike_action = self.config_manager.get("dislike_action") or "blacklist"
        
        if dislike_action == "trash":
            msg = "Dislike this clip?\nIt will be moved to a .trash folder in your clips directory."
        else:
            msg = "Dislike this clip?\nIt won't be shown in random playback again."

        reply = QMessageBox.question(
            self, 
            "Dislike Clip", 
            msg,
            QMessageBox.Yes | QMessageBox.No, 
            QMessageBox.No
        )
        
        if reply == QMessageBox.Yes:
            clip_path = self.current_video

            if dislike_action == "trash":
                self._trash_clip(clip_path)
            else:
                self.blocked_clips.add(clip_path)
                self.config_manager.set("blocked_clips", list(self.blocked_clips))
            
            # Remove from likes if present
            if clip_path in self.liked_clips:
                self.liked_clips.remove(clip_path)
                self.config_manager.set("liked_clips", list(self.liked_clips))
            
            self.status_label.setText("👎 Clip disliked")
            QTimer.singleShot(2000, self._update_status_bar)
            
            # Immediately play next random clip
            self.play_random_clip()

    def _trash_clip(self, filepath):
        """Move a clip to a .trash folder inside the clips directory."""
        if not filepath or not os.path.exists(filepath):
            return
        clips_dir = os.path.dirname(filepath)
        trash_dir = os.path.join(clips_dir, ".trash")
        os.makedirs(trash_dir, exist_ok=True)
        
        filename = os.path.basename(filepath)
        dest = os.path.join(trash_dir, filename)
        # Avoid overwrite: append suffix if needed
        if os.path.exists(dest):
            base, ext = os.path.splitext(filename)
            counter = 1
            while os.path.exists(dest):
                dest = os.path.join(trash_dir, f"{base}_{counter}{ext}")
                counter += 1
        
        try:
            shutil.move(filepath, dest)
        except Exception as e:
            self.status_label.setText(f"⚠ Trash failed: {e}")
            return
        
        # Track for restore: store original path in config
        restore_map = self.config_manager.get("restore_map") or {}
        restore_map[os.path.basename(dest)] = filepath
        self.config_manager.set("restore_map", restore_map)
        
        # Also add to blocked list so it doesn't show up if .trash is inside scan path
        self.blocked_clips.add(filepath)
        self.config_manager.set("blocked_clips", list(self.blocked_clips))

    def _reset_cycle(self):
        """Reshuffle the queue"""
        self._refresh_queue()
        self.video_label.setText("🔀  Queue reshuffled")
        self._update_clip_counter()
        self._update_status_bar()

    # ========================================================================
    # Playback Control
    # ========================================================================

    def _setup_mpv_callbacks(self):
        """Connect MPV property observers to Qt Signals to safely bridge threads"""
        if self.player is None:
            return
        player = self.player  # local ref for type narrowing
        # MPV runs these callbacks on its own background thread
        @player.property_observer('time-pos')
        def time_observer(_name, value):
            if value is not None:
                self.player_signals.time_updated.emit(value)
                
        @player.property_observer('duration')
        def duration_observer(_name, value):
            if value is not None:
                self.player_signals.duration_changed.emit(value)
                
        @player.property_observer('eof-reached')
        def eof_observer(_name, value):
            if value:
                self.player_signals.eof_reached.emit()
                
        @player.property_observer('pause')
        def pause_observer(_name, value):
            if value is not None:
                self.player_signals.playback_state_changed.emit(not value)
                
        # Connect Qt Signals to slots (this runs on the main thread)
        self.player_signals.time_updated.connect(self._on_mpv_time)
        self.player_signals.duration_changed.connect(self._on_mpv_duration)
        self.player_signals.eof_reached.connect(self._on_video_finished)
        self.player_signals.playback_state_changed.connect(self._on_mpv_pause_changed)

    def _on_mpv_time(self, current_time):
        if self._cached_duration > 0 and not self.is_slider_pressed:
            val = int((current_time / self._cached_duration) * 1000)
            self.time_slider.setValue(val)
        self.time_label.setText(self._format_time(int(current_time * 1000)))
        
    def _on_mpv_duration(self, duration):
        self._cached_duration = duration
        self.duration_label.setText(self._format_time(int(duration * 1000)))
        
    def _on_video_finished(self):
        self._heartbeat_timer.stop()
        self._prefetch_timer.stop()
        if self._p2p_active():
            self._p2p.on_eof()
            return
        if self.autoplay_enabled:
            # In a session, only the host triggers autoplay
            client = self._get_session_client()
            if client and not client.is_host:
                self.play_btn.setText("▶  Play")
                self.status_label.setText("⏳ Waiting for host...")
            elif client and client.is_host and self._session_queue:
                # Queue has items — play next from queue instead of random
                client.send_queue_play_next()
                self.status_label.setText("⏭ Playing next from queue...")
            else:
                QTimer.singleShot(50, self.play_random_clip)
        else:
            self.play_btn.setText("▶  Play")
            
    def _on_mpv_pause_changed(self, is_playing):
        if is_playing:
            self.play_btn.setText("⏸  Pause")
            self._apply_current_speed()
        else:
            self.play_btn.setText("▶  Play")

    def _play_video(self, filepath):
        """Play a specific video file"""
        if not self.player:
            return
        if DEBUG_MODE:
            logging.getLogger("rdm").debug(f"_play_video: {filepath}")
            
        self.player.play(filepath)
        # Explicitly unpause — after EOF with keep_open=True, player.pause
        # stays True and player.play() inherits that stale state.
        self.player.pause = False
        
        # Cache FPS after a short delay
        QTimer.singleShot(200, self._cache_fps)
        
        # Update UI with truncated filename
        filename = os.path.basename(filepath)
        display_name = filename if len(filename) <= 65 else filename[:62] + "..."
        self.video_label.setText(f"▶  {display_name}")
        self.video_label.setStyleSheet(f"color: {COLORS['text_primary']}; font-size: 13px; padding: 6px 4px;")
        
        # Show advanced info (file size, resolution, codec) after MPV has loaded
        if self.show_advanced_info:
            QTimer.singleShot(500, lambda p=filepath: self._show_advanced_video_info(p))
        
        # Apply current playback rate from speed button
        self._apply_current_speed()

    def _toggle_play_pause(self):
        """Toggle between play and pause states"""
        if not self.player:
            return
        if self._p2p_active():
            self._p2p.user_toggle()
            return
        self.player.pause = not self.player.pause
        if not self.player.pause:
            self._session_send_play()
        else:
            self._session_send_pause()

    def _toggle_slow_motion(self):
        """Toggle between 0.5x and 1.0x speed"""
        if not self.player:
            return
        if self.slow_mo_btn.isChecked():
            self.slow_mo_btn.set_speed(0.5)
            self.player.speed = 0.5
        else:
            self.slow_mo_btn.set_speed(1.0)
            self.player.speed = 1.0
        if self._p2p_active():
            self._p2p.user_speed(self.player.speed)

    def _toggle_slow_motion_keyboard(self):
        """Toggle slow motion via keyboard"""
        self.slow_mo_btn.setChecked(not self.slow_mo_btn.isChecked())
        self._toggle_slow_motion()
        
    def _set_playback_speed(self, speed):
        """Set playback speed from scroll wheel"""
        if not self.player:
            return
        self.player.speed = speed
        self.status_label.setText(f"Speed: {speed}x")
        QTimer.singleShot(1500, self._update_status_bar)
        self._session_send_speed(speed)
        
    def _apply_current_speed(self):
        """Apply the current speed setting from the button"""
        if not self.player:
            return
        if self._p2p_active():
            return  # P2P sync owns the speed (incl. small drift nudges)
        speed = self.slow_mo_btn.current_speed
        self.player.speed = speed

    def _stop(self):
        """Stop playback completely. In fullscreen, exit fullscreen instead."""
        if self._is_fullscreen:
            self._toggle_fullscreen()
            return
        if not self.player:
            return
        self.player.stop()
        self._operation_status = ""  # Clear any persistent operation status
        self._prefetch_video_id = None
        self._heartbeat_timer.stop()
        self._prefetch_timer.stop()
        self.play_btn.setText("▶  Play")
        self.time_slider.setValue(0)
        self.time_label.setText("0:00")
        self.video_label.setText("⏹  Stopped — Press Space to play next clip")
        self.video_label.setStyleSheet(f"color: {COLORS['text_secondary']}; font-size: 13px; padding: 6px 4px;")

    def _skip(self, ms):
        """Skip forward or backward by milliseconds"""
        if not self.player:
            return
        current = self.player.time_pos or 0.0
        duration = self.player.duration or 0.0
        new_time = max(0, min(duration, current + (ms / 1000.0)))
        self.player.seek(new_time, reference='absolute')
        self._session_send_seek(new_time)

    def _cache_fps(self):
        """Cache the FPS of current video"""
        if not self.player:
            return
        fps = self.player.estimated_vf_fps or self.player.container_fps
        try:
            fps_val = float(fps) if fps else 0.0
            self._cached_fps = fps_val if fps_val > 0 else 0.0
        except (TypeError, ValueError):
            self._cached_fps = 0.0

    def _get_frame_duration_ms(self):
        """Get the duration of one frame in milliseconds based on cached fps"""
        if self._cached_fps > 0:
            return max(1, int(1000 / self._cached_fps))  # e.g., 60fps -> 16ms, 120fps -> 8ms
        return 33  # Default to ~30fps if unknown

    def _frame_step_forward(self):
        """Advance one frame forward"""
        if not self.player:
            return
        self.player.pause = True
        self.player.command('frame-step')
        if self._p2p_active():
            self._p2p.user_frame_step()
        fps = self._cached_fps or 30
        self.status_label.setText(f"⏭ +1 frame ({fps:.0f}fps)")
        QTimer.singleShot(1000, self._update_status_bar)

    def _frame_step_backward(self):
        """Step backward one frame"""
        if not self.player:
            return
        self.player.pause = True
        self.player.command('frame-back-step')
        if self._p2p_active():
            self._p2p.user_frame_step()
        fps = self._cached_fps or 30
        self.status_label.setText(f"⏮ -1 frame ({fps:.0f}fps)")
        QTimer.singleShot(1000, self._update_status_bar)

    def _on_slider_moved(self, position):
        """Update time label while dragging, but don't seek yet"""
        if self._cached_duration > 0:
            pos_sec = (position / 1000.0) * self._cached_duration
            self.time_label.setText(self._format_time(int(pos_sec * 1000)))

    def _set_position(self, position):
        """Set video position from slider (called on release only)"""
        if not self.player:
            return
        if self._cached_duration > 0:
            pos_sec = (position / 1000.0) * self._cached_duration
            self.player.seek(pos_sec, reference='absolute')
            self._session_send_seek(pos_sec)

    def _slider_pressed(self):
        """Handle slider press — suppress time-pos observer updates"""
        self.is_slider_pressed = True

    def _slider_released(self):
        """Handle slider release — perform the actual seek"""
        self.is_slider_pressed = False
        self._set_position(self.time_slider.value())

    def _set_volume(self, volume):
        """Set audio volume"""
        if self.player:
            self.player.volume = volume
        self.volume_label.setText(f"{volume}%")
        
        # Save volume preference (but don't persist 0 from muting)
        if volume > 0:
            self.config_manager.set("volume", volume)
        
        # Update icon based on volume level
        if volume == 0:
            self.volume_icon.setText("🔇")
        elif volume < 33:
            self.volume_icon.setText("🔈")
        elif volume < 66:
            self.volume_icon.setText("🔉")
        else:
            self.volume_icon.setText("🔊")

    def _toggle_mute(self):
        """Toggle mute state"""
        if self.volume_slider.value() > 0:
            self._unmute_volume = self.volume_slider.value()  # Remember for unmute only
            self.volume_slider.setValue(0)
        else:
            self.volume_slider.setValue(int(getattr(self, '_unmute_volume', None) or self._last_volume or 80))

    # ========================================================================
    # UI Updates
    # ========================================================================

    def _update_clip_counter(self):
        """Update the clip counter display"""
        if not self.play_queue:
             self.clip_counter.setText("0 / 0")
             return
             
        current = self.queue_index + 1
        total = len(self.play_queue)
        self.clip_counter.setText(f"{current} / {total}")

    def _update_status_bar(self):
        """Update the status bar with current state info"""
        # Don't overwrite persistent operation status
        if self._operation_status:
            self.status_label.setText(self._operation_status)
            return
        if not self.play_queue:
            self.status_label.setText("Ready")
            return
            
        remaining = len(self.play_queue) - (self.queue_index + 1)
        
        parts = [f"{remaining:,} remaining"]
        
        if self.autoplay_enabled:
            parts.append("Autoplay ON")
        
        if self.show_advanced_info and self.current_video and os.path.exists(self.current_video):
            size = self._format_file_size(os.path.getsize(self.current_video))
            parts.append(size)
        
        self.status_label.setText("  •  ".join(parts))

    def _show_advanced_video_info(self, filepath):
        """Show advanced video metadata in the status label."""
        if not self.player:
            return
        is_url = filepath.startswith("http://") or filepath.startswith("https://")
        try:
            parts = []
            # File size (only for local files)
            if not is_url and os.path.exists(filepath):
                size = self._format_file_size(os.path.getsize(filepath))
                parts.append(size)
            # Resolution from MPV
            vp = self.player.video_params
            if isinstance(vp, dict) and 'w' in vp and 'h' in vp:
                parts.append(f"{vp['w']}×{vp['h']}")
            # Video codec
            vcodec = self.player.video_codec
            if isinstance(vcodec, str) and vcodec:
                # Simplify codec string (e.g. "h264 (High)" → "h264")
                parts.append(vcodec.split()[0] if ' ' in vcodec else vcodec)
            if parts:
                self.status_label.setText("  •  ".join(parts))
        except Exception:
            pass  # MPV properties may not be available yet

    @staticmethod
    def _format_file_size(size_bytes):
        """Format bytes to human-readable string."""
        if size_bytes < 1024:
            return f"{size_bytes} B"
        elif size_bytes < 1024 * 1024:
            return f"{size_bytes / 1024:.1f} KB"
        elif size_bytes < 1024 * 1024 * 1024:
            return f"{size_bytes / (1024 * 1024):.1f} MB"
        else:
            return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"

    @staticmethod
    def _format_time(ms):
        """Format milliseconds to M:SS or H:MM:SS"""
        if ms < 0:
            return "0:00"
        
        total_seconds = ms // 1000
        hours = total_seconds // 3600
        minutes = (total_seconds % 3600) // 60
        seconds = total_seconds % 60
        
        if hours > 0:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes}:{seconds:02d}"

    # ========================================================================
    # Event Handlers
    # ========================================================================

    def eventFilter(self, obj, event):
        """Catch double-click on video frame for fullscreen toggle."""
        if obj is self.video_frame and event.type() == QEvent.Type.MouseButtonDblClick:
            self._toggle_fullscreen()
            return True
        return super().eventFilter(obj, event)

    def _toggle_fullscreen(self):
        """Toggle between fullscreen and normal window mode."""
        if self._is_fullscreen:
            # Restore normal window
            self.showNormal()
            navbar = self.menuBar()
            if navbar:
                navbar.setVisible(True)
            self.controls_container.setVisible(True)
            self.controls_container.setMaximumHeight(16777215)
            if self._session_panel and self._session_active:
                self._session_panel.setVisible(True)
            self._is_fullscreen = False
        else:
            # Save state and go fullscreen
            self.showFullScreen()
            navbar = self.menuBar()
            if navbar:
                navbar.setVisible(False)
            # Keep controls visible (auto-hide will handle them if enabled)
            if not self.auto_hide_controls:
                self.controls_container.setVisible(True)
            if self._session_panel:
                self._session_panel.setVisible(False)
            self._is_fullscreen = True

    def keyPressEvent(self, event):
        """Handle Escape to exit fullscreen."""
        if event.key() == Qt.Key.Key_Escape and self._is_fullscreen:
            self._toggle_fullscreen()
            return
        super().keyPressEvent(event)

    def mouseMoveEvent(self, event):
        """Handle mouse movement for auto-hide controls"""
        if self.auto_hide_controls:
            self._show_controls()
            # Only start hide timer if mouse is over video area
            if self._is_mouse_over_video(event.pos()):
                self.hide_controls_timer.start()
            else:
                self.hide_controls_timer.stop()
        super().mouseMoveEvent(event)
        
    def _is_mouse_over_video(self, pos):
        """Check if mouse position is over the video frame area"""
        if hasattr(self, 'video_frame'):
            video_rect = self.video_frame.geometry()
            # Map to parent coordinates
            parent = self.video_frame.parent()
            if parent is None:
                return True
            video_global = parent.mapToParent(video_rect.topLeft())
            video_rect.moveTopLeft(video_global)
            return video_rect.contains(pos)
        return True
        
    def enterEvent(self, event):
        """Show controls when mouse enters window"""
        if self.auto_hide_controls:
            self._show_controls()
            self.hide_controls_timer.stop()
        super().enterEvent(event)
        
    def leaveEvent(self, event):
        """Start hide timer when mouse leaves window"""
        if self.auto_hide_controls:
            self.hide_controls_timer.start()
        super().leaveEvent(event)
        
    def _show_controls(self):
        """Show the controls bar with slide animation"""
        if hasattr(self, 'controls_container'):
            self.controls_container.setVisible(True)
            # Animate opacity/position
            if hasattr(self, '_controls_animation'):
                self._controls_animation.stop()
            self.controls_container.setMaximumHeight(16777215)  # QWIDGETSIZE_MAX — remove constraint
            
    def _hide_controls(self):
        """Hide the controls bar with slide animation if auto-hide is enabled"""
        if self.auto_hide_controls and hasattr(self, 'controls_container'):
            # Animate slide out by reducing max height
            self._controls_animation = QPropertyAnimation(self.controls_container, b"maximumHeight")
            self._controls_animation.setDuration(200)
            self._controls_animation.setStartValue(self.controls_container.height())
            self._controls_animation.setEndValue(0)
            self._controls_animation.setEasingCurve(QEasingCurve.OutQuad)
            self._controls_animation.finished.connect(lambda: self.controls_container.setVisible(False) if self.auto_hide_controls else None)
            self._controls_animation.start()

    # ========================================================================
    # Session (Watch Together) Integration
    # ========================================================================

    def _set_session_phase(self, phase, video_id=None):
        """Transition to a new session workflow phase with validation."""
        old = self._session_phase
        if phase != SessionPhase.IDLE and old != SessionPhase.IDLE:
            if DEBUG_MODE:
                logging.getLogger("rdm").debug(
                    f"Session phase override: {old.value} → {phase.value} (expected IDLE)")
        self._session_phase = phase
        if phase == SessionPhase.IDLE:
            self._phase_video_id = None
            self._phase_timeout_timer.stop()
        else:
            if video_id is not None:
                self._phase_video_id = video_id
            self._phase_timeout_timer.start()
        if DEBUG_MODE:
            logging.getLogger("rdm").debug(f"Session phase: {old.value} → {phase.value}")

    def _on_phase_timeout(self):
        """Force-reset to IDLE if stuck in a non-IDLE phase for >60s."""
        if self._session_phase != SessionPhase.IDLE:
            logging.getLogger("rdm").warning(
                f"Session phase timeout — stuck in {self._session_phase.value}, forcing IDLE")
            self._set_session_phase(SessionPhase.IDLE)
            self.status_label.setText("⚠ Session phase timeout — reset")
            QTimer.singleShot(3000, self._update_status_bar)

    @property
    def _session_uploading(self):
        return self._session_phase == SessionPhase.UPLOADING

    @_session_uploading.setter
    def _session_uploading(self, value):
        if value:
            self._set_session_phase(SessionPhase.UPLOADING)
        else:
            self._set_session_phase(SessionPhase.IDLE)

    def _toggle_session_panel(self):
        """Show/hide the session panel."""
        if self._session_panel:
            visible = not self._session_panel.isVisible()
            self._session_panel.setVisible(visible)
            self._session_active = visible
            if hasattr(self, 'toggle_session_action'):
                self.toggle_session_action.setChecked(visible)

    def _session_auto_share(self):
        """Upload + share the current clip to the session."""
        client = self._get_session_client()
        if client and self.current_video and os.path.exists(self.current_video):
            # File size warning (configurable, default 500 MB)
            file_size = os.path.getsize(self.current_video)
            warn_mb = self.config_manager.get("upload_size_warning_mb") or 500
            if warn_mb > 0 and file_size > warn_mb * 1024 * 1024:
                size_str = self._format_file_size(file_size)
                reply = QMessageBox.question(
                    self, "Large File Warning",
                    f"This clip is {size_str}.\nUpload may take a while. Continue?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    self._set_session_phase(SessionPhase.IDLE)
                    self.status_label.setText("Upload cancelled")
                    return

            self._session_uploading = True
            if DEBUG_MODE:
                logging.getLogger("rdm").debug(f"Auto-sharing: {self.current_video}")
            if self._session_panel:
                filename = os.path.basename(self.current_video)
                self._session_panel.progress_label.setText("⏳ Sharing clip...")
                activity = f"📤 You shared {filename}"
                if self.show_advanced_info:
                    size = self._format_file_size(file_size)
                    activity += f" ({size})"
                self._session_panel.add_activity(activity)
            client.upload_and_play(self.current_video)

    def _on_random_clip_requested(self):
        """Server picked us to provide a random clip for the shared pool."""
        if self._session_phase != SessionPhase.IDLE:
            # Already busy — tell server we can't provide a clip right now
            client = self._get_session_client()
            if client:
                client.send_pool_exhausted()
            return
        if not self.play_queue:
            self._refresh_queue()
        if not self.play_queue:
            self.status_label.setText("⚠ No clips to share")
            # Notify server we're exhausted
            client = self._get_session_client()
            if client:
                client.send_pool_exhausted()
            return
        # Pick a random clip and share it (don't play locally — wait for all_ready)
        self.queue_index += 1
        if self.queue_index >= len(self.play_queue):
            # Queue exhausted — notify server
            client = self._get_session_client()
            if client:
                client.send_pool_exhausted()
            self.status_label.setText("🎲 Meine Clips aufgebraucht")
            return
        self.current_video = self.play_queue[self.queue_index]
        self._update_navigation_state()
        filename = os.path.basename(self.current_video)
        self.video_label.setText(f"⏳ Uploading: {filename}")
        self.status_label.setText("⏳ Syncing with session...")
        self._session_auto_share()

    def _on_pool_reset(self):
        """All users exhausted — reshuffle queue and start over."""
        if self.play_queue:
            random.shuffle(self.play_queue)
        self.queue_index = -1
        self.status_label.setText("🔄 Pool reset — reshuffled!")
        QTimer.singleShot(2000, self._update_status_bar)

    def _request_prefetch(self):
        """Host sends a prefetch request to the server after all_ready."""
        client = self._get_session_client()
        if not client or not client.is_host:
            return
        # If session queue has items, prefetch the next queued video
        if self._session_queue:
            next_item = self._session_queue[0]
            vid = next_item.get("video_id", "")
            if vid:
                self._prefetch_video_id = vid
                client.download_video(vid)
                return
        # Otherwise, use shared pool prefetch
        if self._session_shared_pool and len(getattr(client, '_videos', {})) >= 0:
            client.send_request_prefetch()

    def _on_prefetch_clip_requested(self):
        """Server picked us to upload a prefetch clip."""
        if not self.play_queue:
            self._refresh_queue()
        if not self.play_queue:
            return  # Silent — prefetch is optional
        # Peek at next clip without advancing the queue index
        next_idx = self.queue_index + 1
        if next_idx >= len(self.play_queue):
            return  # Exhausted, don't prefetch
        clip = self.play_queue[next_idx]
        if not os.path.exists(clip):
            return
        client = self._get_session_client()
        if client:
            client.upload_prefetch(clip)

    def _on_prefetch_available(self, video_id: str, filename: str):
        """A prefetched video is available — download silently in background."""
        client = self._get_session_client()
        if not client:
            return
        # Store the prefetch video_id for the host to use later
        if self.is_host_in_session():
            self._prefetch_video_id = video_id
        # Download in background (no UI updates — this is speculative)
        client.download_video(video_id)

    def _update_session_dot(self, connected):
        """Update the session menu title with a green/grey dot."""
        if not hasattr(self, '_session_menu') or self._session_menu is None:
            return
        dot = "🟢" if connected else "⚫"
        self._session_menu.setTitle(f"{dot} Session")

    def _p2p_active(self) -> bool:
        return self._p2p is not None and self._p2p.active

    def _toggle_p2p_panel(self):
        if self._p2p_panel:
            visible = not self._p2p_panel.isVisible()
            self._p2p_panel.setVisible(visible)
            if hasattr(self, 'toggle_p2p_action'):
                self.toggle_p2p_action.setChecked(visible)

    def p2p_pick_next_clip(self):
        """P2P: the host asked us for the next clip. Returns a path or None."""
        if not self.play_queue:
            self._refresh_queue()
        for _ in range(len(self.play_queue)):
            self.queue_index += 1
            if self.queue_index >= len(self.play_queue):
                return None  # our list is used up for this round
            path = self.play_queue[self.queue_index]
            if os.path.exists(path):
                # current_video is set by the P2P controller once this clip
                # actually plays (it may be prepared as the *next* clip).
                return path
        return None

    def _get_session_client(self):
        """Get the active session client, or None."""
        if self._session_panel and self._session_panel.session_client:
            client = self._session_panel.session_client
            if client.is_connected:
                return client
        return None

    def is_host_in_session(self) -> bool:
        """True if we are connected to a session and are the host."""
        client = self._get_session_client()
        return client is not None and client.is_host

    def _session_send_play(self):
        """Notify the session that we pressed play."""
        if self._ignore_remote:
            return
        client = self._get_session_client()
        if client and self.player:
            pos = float(self.player.time_pos or 0.0)
            client.send_play(pos)
            self._heartbeat_timer.start()

    def _session_send_pause(self):
        """Notify the session that we pressed pause."""
        if self._ignore_remote:
            return
        client = self._get_session_client()
        if client and self.player:
            pos = float(self.player.time_pos or 0.0)
            client.send_pause(pos)
            self._heartbeat_timer.stop()

    def _session_send_seek(self, position):
        """Notify the session that we seeked."""
        if self._p2p_active():
            self._p2p.user_seek(position)
            return
        if self._ignore_remote:
            return
        client = self._get_session_client()
        if client:
            client.send_seek(position)
            if self._heartbeat_timer.isActive():
                self._heartbeat_timer.start()  # Reset to full 5s interval

    def _session_send_speed(self, speed):
        """Notify the session of speed change."""
        if self._p2p_active():
            self._p2p.user_speed(speed)
            return
        if self._ignore_remote:
            return
        client = self._get_session_client()
        if client:
            client.send_speed(speed)

    # ---- Remote event handlers (called by SessionPanel signals) ----

    def _on_remote_play(self, position, username):
        """Another user pressed play."""
        if DEBUG_MODE:
            logging.getLogger("rdm").debug(f"Remote PLAY from {username} at pos={position:.4f}")
        if not self.player:
            return
        self._ignore_remote = True
        self.player.seek(position, reference='absolute')
        if self.player.pause:
            self.player.pause = False
            self.play_btn.setText("⏸  Pause")
            self._apply_current_speed()
        self.status_label.setText(f"▶ {username} pressed play")
        QTimer.singleShot(2000, self._update_status_bar)
        self._ignore_remote = False
        self._heartbeat_timer.start()  # Resume heartbeat on unpause

    def _on_remote_pause(self, position, username):
        """Another user pressed pause."""
        if not self.player:
            return
        self._ignore_remote = True
        if not self.player.pause:
            self.player.pause = True
            self.play_btn.setText("▶  Play")
        self.player.seek(position, reference='absolute')
        self.status_label.setText(f"⏸ {username} paused")
        QTimer.singleShot(2000, self._update_status_bar)
        self._ignore_remote = False
        self._heartbeat_timer.stop()

    def _on_remote_seek(self, position, username):
        """Another user seeked."""
        if not self.player:
            return
        self._ignore_remote = True
        self.player.seek(position, reference='absolute')
        self.status_label.setText(f"⏩ {username} seeked")
        QTimer.singleShot(2000, self._update_status_bar)
        self._ignore_remote = False
        if self._heartbeat_timer.isActive():
            self._heartbeat_timer.start()  # Reset to full 5s interval

    def _on_remote_speed(self, speed, username):
        """Another user changed speed."""
        if not self.player:
            return
        self._ignore_remote = True
        self.player.speed = speed
        self.slow_mo_btn.set_speed(speed)
        self.status_label.setText(f"Speed: {speed}x by {username}")
        QTimer.singleShot(2000, self._update_status_bar)
        self._ignore_remote = False

    # ---- Heartbeat (desync correction) ----

    def _send_position_heartbeat(self):
        """Periodically send current position to peers (host only)."""
        client = self._get_session_client()
        if not client or not client.is_host:
            return
        if not self.player or self.player.pause:
            return
        pos = self.player.time_pos
        if pos is None:
            return
        client.send_position_heartbeat(float(pos), float(self.player.speed or 1.0))

    def _on_position_heartbeat(self, host_pos, host_speed):
        """Received host position — correct drift if needed (guest only)."""
        client = self._get_session_client()
        if not client or client.is_host:
            return  # Host doesn't correct to itself
        if not self.player or self.player.pause:
            return
        my_pos = self.player.time_pos
        if my_pos is None:
            return
        # RTT compensation: host moved forward during network travel (~half RTT)
        compensated = host_pos + (self._last_ping_ms / 2000.0) * host_speed
        drift = abs(float(my_pos) - compensated)
        if drift < 0.5:
            pass  # Normal jitter
        elif drift <= 5.0:
            self._ignore_remote = True
            self.player.seek(compensated, reference='absolute')
            self._ignore_remote = False
        else:
            self._ignore_remote = True
            self.player.seek(compensated, reference='absolute')
            self._ignore_remote = False
            self.status_label.setText("🔄 Sync korrigiert")
            QTimer.singleShot(2000, self._update_status_bar)
        # Speed mismatch correction
        if host_speed != self.player.speed:
            self._ignore_remote = True
            self.player.speed = host_speed
            self.slow_mo_btn.set_speed(host_speed)
            self._ignore_remote = False

    def _on_remote_play_video(self, video_id, filename, username):
        """Another user wants to play a video — stream it immediately."""
        if DEBUG_MODE:
            logging.getLogger("rdm").debug(f"Remote PLAY_VIDEO from {username}: {filename} (id={video_id})")
        # Ignore if we're mid-transition (downloading, waiting for ready, etc.)
        if self._session_phase not in (SessionPhase.IDLE, SessionPhase.SYNCING):
            if DEBUG_MODE:
                logging.getLogger("rdm").debug(f"Ignoring PLAY_VIDEO — phase is {self._session_phase.value}")
            return
        self._prefetch_video_id = None
        self._prefetch_timer.stop()
        self.status_label.setText(f"📥 {username} is sharing: {filename}")
        client = self._get_session_client()
        if client:
            # Try local first, then stream URL
            local = client.get_local_video_path(video_id)
            stream_url = client.get_stream_url(video_id)
            source = local or stream_url
            if source:
                self._play_session_video(video_id, source)
                # Background-cache if streaming
                if not local:
                    client.download_video(video_id)

    def _play_session_video(self, video_id, local_path):
        """Play a session video from a local path or stream URL."""
        is_url = local_path.startswith("http://") or local_path.startswith("https://")
        if is_url or os.path.exists(local_path):
            self._ignore_remote = True
            self._playing_remote_clip = True  # Don't re-share when this clip ends
            self.current_video = local_path
            self._play_video(local_path)
            self._ignore_remote = False

    def _load_session_video(self, local_path):
        """Load a session video into the player but don't start playback.
        Accepts local file paths or HTTP stream URLs.
        Used for ready-sync: load the video, pause, then wait for all_ready."""
        is_url = local_path.startswith("http://") or local_path.startswith("https://")
        if (is_url or os.path.exists(local_path)) and self.player:
            self._ignore_remote = True
            self._playing_remote_clip = True
            self.current_video = local_path
            self._play_video(local_path)
            # Immediately pause — we need to wait for all_ready before playback
            self.player.pause = True
            self.play_btn.setText("▶  Play")
            self._ignore_remote = False

    def closeEvent(self, event):
        """Clean up on window close"""
        self.hide_controls_timer.stop()
        if hasattr(self, '_controls_animation'):
            self._controls_animation.stop()
        # Stop session timers
        if hasattr(self, '_phase_timeout_timer'):
            self._phase_timeout_timer.stop()
        if hasattr(self, '_heartbeat_timer'):
            self._heartbeat_timer.stop()
        if hasattr(self, '_prefetch_timer'):
            self._prefetch_timer.stop()
        # Clean up session
        if self._session_panel:
            self._session_panel.cleanup()
        if self._p2p is not None:
            self._p2p.leave()
        if self.player:
            try:
                self.player.terminate()
            except:
                pass
        event.accept()


# ============================================================================
# Debug Mode
# ============================================================================

DEBUG_MODE = False

def _setup_debug():
    """Configure verbose logging and exception hooks for debug mode."""
    global DEBUG_MODE
    DEBUG_MODE = True

    # Verbose logging to console
    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    log = logging.getLogger("rdm")
    log.info("Debug mode enabled")

    # Also crank up session_client logging
    logging.getLogger("rdm-session").setLevel(logging.DEBUG)

    # Global exception hook — print to console instead of silently crashing
    def _exception_hook(exc_type, exc_value, exc_tb):
        log.critical("Unhandled exception:", exc_info=(exc_type, exc_value, exc_tb))
        traceback.print_exception(exc_type, exc_value, exc_tb)
    sys.excepthook = _exception_hook


# ============================================================================
# Application Entry Point
# ============================================================================

def main():
    parser = argparse.ArgumentParser(description="Random Clip Player")
    parser.add_argument("--debug", action="store_true", help="Enable debug mode (verbose logging, console output)")
    args = parser.parse_args()

    if args.debug:
        _setup_debug()

    # Clean up leftover .old file from a previous update
    if "__compiled__" in globals() or getattr(sys, "frozen", False):
        old_exe = sys.executable + ".old"
        try:
            if os.path.exists(old_exe):
                os.remove(old_exe)
        except OSError:
            pass

    # Note: High DPI scaling is always enabled in Qt6/PySide6
    app = QApplication(sys.argv)
    # Qt resets LC_NUMERIC on startup; libmpv requires it to be "C" to avoid a segfault
    locale.setlocale(locale.LC_NUMERIC, "C")
    app.setApplicationName("Random Clip Player")
    app.setStyle('Fusion')
    
    # Set application-wide font
    font = QFont("Segoe UI", 10)
    app.setFont(font)
    
    player = VideoPlayer()

    # Debug overlay: show a small label in the title bar
    if DEBUG_MODE:
        player.setWindowTitle(f"Random Clip Player v{VERSION} [DEBUG]")
        if player.player is not None:
            try:
                logging.getLogger("rdm").info(f"MPV version: {player.player.mpv_version}")
            except Exception:
                pass
        logging.getLogger("rdm").info(f"Python: {sys.version}")
        logging.getLogger("rdm").info(f"Session module: {'available' if SESSION_AVAILABLE else 'NOT available'}")

    player.show()

    # Auto-update check (non-blocking, background thread)
    def _on_update_available(tag, notes, download_url):
        dlg = UpdateDialog(tag, notes, download_url, player.config_manager, parent=player)
        dlg.exec()

    updater = UpdateChecker(player.config_manager)
    updater.signals.update_available.connect(_on_update_available)
    # Keep reference alive
    player._update_checker = updater
    updater.check()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
