"""ARCHIVED — not imported, not built.

Code of the old server-based Watch Together, cut out of
random_clip_player.py in 5.0.1. Kept only as reference. The fully wired
version is in git tag v5.0.0 (random_clip_player.py).

Sections:
  1. SessionPhase (module level)
  2. TransferOverlay (upload/download overlay on the video)
  3. QueueWidget + SessionPanel (the Watch Together sidebar)
  4. VideoPlayer methods (indented as in the class)
  5. VideoPlayer hooks: snippets that lived inside other methods
"""
# flake8: noqa
# fmt: off

# ============================================================================
# 1. SessionPhase
# ============================================================================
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
# 2. TransferOverlay
# ============================================================================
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



# ============================================================================
# 3. QueueWidget + SessionPanel
# ============================================================================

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
# 4. VideoPlayer methods
# ============================================================================
class _VideoPlayerSessionMethods:  # (were methods of VideoPlayer)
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


# ============================================================================
# 5. Snippets removed from other VideoPlayer methods
# ============================================================================
# # --- VideoPlayer.__init__ state ---
#         # Session (Watch Together) state
#         self._session_active = False
#         self._ignore_remote = False  # Prevent echo loops
#         self._session_panel = None
#         self._p2p = None
#         self._p2p_panel = None
#         self._session_shared_pool = False  # Shared random pool mode
#         self._playing_remote_clip = False  # True when current clip came from another user
#         self._session_phase = SessionPhase.IDLE
#         self._phase_video_id: str | None = None
#         self._phase_timeout_timer = QTimer()
#         self._phase_timeout_timer.setInterval(60000)
#         self._phase_timeout_timer.setSingleShot(True)
#         self._phase_timeout_timer.timeout.connect(self._on_phase_timeout)
#         self._last_ping_ms = 0             # Latest RTT for heartbeat compensation
#         self._heartbeat_timer = QTimer()
#         self._heartbeat_timer.setInterval(5000)
#         self._heartbeat_timer.timeout.connect(self._send_position_heartbeat)
#         self._prefetch_video_id: str | None = None   # video_id of prefetched clip
#         self._session_queue: list = []               # Current session video queue
#         self._prefetch_timer = QTimer()
#         self._prefetch_timer.setInterval(3000)
#         self._prefetch_timer.setSingleShot(True)
#         self._prefetch_timer.timeout.connect(self._request_prefetch)
#
#
# # --- VideoPlayer._setup_menu: Session menu ---
#         # Session Menu (Watch Together)
#         if SESSION_AVAILABLE:
#             self._session_dot = "⚫"  # Disconnected
#             self._session_menu_label = f"{self._session_dot} Session"
#             session_menu = navbar.addMenu(self._session_menu_label)
#             assert session_menu is not None
#             self._session_menu = session_menu
#
#             self.toggle_session_action = QAction("Toggle Session Panel", self)
#             self.toggle_session_action.setShortcut("Ctrl+T")
#             self.toggle_session_action.setCheckable(True)
#             self.toggle_session_action.triggered.connect(self._toggle_session_panel)
#             session_menu.addAction(self.toggle_session_action)
#
#         if P2P_AVAILABLE:
#             menu = getattr(self, '_session_menu', None) or navbar.addMenu("Session")
#             self.toggle_p2p_action = QAction("Watch Together (P2P)", self)
#             self.toggle_p2p_action.setShortcut("Ctrl+Shift+T")
#
#
# # --- VideoPlayer._open_session_for_viewer ---
#     def _open_session_for_viewer(self):
#         """Open and show the session panel for viewer-only users."""
#         if self._session_panel:
#             self._session_panel.setVisible(True)
#             self._session_active = True
#             if hasattr(self, 'toggle_session_action'):
#                 self.toggle_session_action.setChecked(True)
#
#
# # --- VideoPlayer._setup_ui: transfer overlay ---
#         # Transfer overlay (sits on top of video container)
#         self._transfer_overlay = TransferOverlay(video_container)
#
#
# # --- VideoPlayer._setup_ui: session panel ---
#         # Session panel (hidden by default)
#         if SESSION_AVAILABLE:
#             self._session_panel = SessionPanel(self.config_manager, self)
#             self._session_panel.setVisible(False)
#             top_layout.addWidget(self._session_panel)
#
#
#
# # --- VideoPlayer.play_random_clip: start ---
#         # Block if session is busy with another clip-change
#         if self._session_phase != SessionPhase.IDLE:
#             self._operation_status = f"⏳ {self._session_phase.value} in progress..."
#             self.status_label.setText(self._operation_status)
#             return
#
#         self._playing_remote_clip = False
#
#         client = self._get_session_client()
#         if DEBUG_MODE:
#             logging.getLogger("rdm").debug(f"play_random_clip: queue_len={len(self.play_queue)}, idx={self.queue_index}, shared_pool={self._session_shared_pool}, in_session={client is not None}")
#
#         # Session queue takes priority (like Spotify queue)
#         if client and client.is_host and self._session_queue:
#             client.send_queue_play_next()
#             self.status_label.setText("⏭ Playing next from queue...")
#             return
#
#         # In session with shared pool: ask server to pick a random user
#         if client and self._session_shared_pool:
#             # Use prefetched video if available (already uploaded + downloaded by all)
#             if self._prefetch_video_id:
#                 vid = self._prefetch_video_id
#                 self._prefetch_video_id = None
#                 self._prefetch_timer.stop()
#                 self._set_session_phase(SessionPhase.DOWNLOADING, vid)
#                 client.send_play_video(vid)
#                 self.status_label.setText("⚡ Playing prefetched clip...")
#                 return
#             client.send_request_random()
#             self.status_label.setText("🎲 Requesting random clip from pool...")
#             return
#
#
# # --- VideoPlayer.play_random_clip: upload ---
#         self.current_video = self.play_queue[self.queue_index]
#         self._update_navigation_state()
#
#         # In session mode: DON'T play locally — upload first, wait for all_ready
#         if client:
#             filename = os.path.basename(self.current_video)
#             self.video_label.setText(f"⏳ Uploading: {filename}")
#             self.video_label.setStyleSheet(f"color: {COLORS['accent_orange']}; font-size: 13px; padding: 6px 4px;")
#             self._operation_status = "⏳ Syncing with session..."
#             self.status_label.setText(self._operation_status)
#             self._session_auto_share()
#             return
#
#         # Not in session — play locally immediately
#         self._operation_status = ""
#
# # --- VideoPlayer.play_previous_clip ---
#         if self._session_phase != SessionPhase.IDLE:
#             self._operation_status = f"⏳ {self._session_phase.value} in progress..."
#             self.status_label.setText(self._operation_status)
#             return
#         self._playing_remote_clip = False
#         self._prefetch_video_id = None
#         self._prefetch_timer.stop()
#         if self.queue_index > 0:
#             self.queue_index -= 1
#             self.current_video = self.play_queue[self.queue_index]
#             self._update_navigation_state()
#
#             # In session mode: upload first, don't play locally
#             client = self._get_session_client()
#             if client:
#                 filename = os.path.basename(self.current_video)
#                 self.video_label.setText(f"⏳ Uploading: {filename}")
#                 self._operation_status = "⏳ Syncing with session..."
#                 self.status_label.setText(self._operation_status)
#                 self._session_auto_share()
#                 return
#
#             # Not in session — play locally
#             self._operation_status = ""
#
# # --- VideoPlayer._on_video_finished ---
#     def _on_video_finished(self):
#         self._heartbeat_timer.stop()
#         self._prefetch_timer.stop()
#         if self._p2p_active():
#             self._p2p.on_eof()
#             return
#         if self.autoplay_enabled:
#             # In a session, only the host triggers autoplay
#             client = self._get_session_client()
#             if client and not client.is_host:
#                 self.play_btn.setText("▶  Play")
#                 self.status_label.setText("⏳ Waiting for host...")
#             elif client and client.is_host and self._session_queue:
#                 # Queue has items — play next from queue instead of random
#                 client.send_queue_play_next()
#                 self.status_label.setText("⏭ Playing next from queue...")
#             else:
#                 QTimer.singleShot(50, self.play_random_clip)
#
#
# # --- VideoPlayer._toggle_play_pause ---
#         self.player.pause = not self.player.pause
#         if not self.player.pause:
#             self._session_send_play()
#         else:
#             self._session_send_pause()
#
#
# # --- VideoPlayer.closeEvent ---
#         # Stop session timers
#         if hasattr(self, '_phase_timeout_timer'):
#             self._phase_timeout_timer.stop()
#         if hasattr(self, '_heartbeat_timer'):
#             self._heartbeat_timer.stop()
#         if hasattr(self, '_prefetch_timer'):
#             self._prefetch_timer.stop()
#         # Clean up session
#         if self._session_panel:
#             self._session_panel.cleanup()
