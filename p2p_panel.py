"""Watch Together (P2P) — Qt side panel and the glue to the video player.

``P2PController`` owns the ``P2PSession`` and keeps the local mpv player on
the shared state (``Follower`` tick every 250 ms). ``P2PPanel`` is the
sidebar: create/join via copy-paste codes, participants with live loading
progress, activity log.

The VideoPlayer calls the ``user_*`` methods from its input handlers while
``controller.active`` is True. Applying the shared state never produces a
message, so there are no echo loops (replaces ``_ignore_remote``).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Optional

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QCheckBox, QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QListWidget, QPlainTextEdit, QProgressBar,
                               QPushButton, QVBoxLayout, QWidget)

from p2p.clips import ClipMeta
from p2p.codes import CodeError
from p2p.session import P2PSession, SessionEvents
from p2p.sync_core import Follower, PlaybackState, PlayerStatus
from p2p import watchcopy

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".m4v", ".webm", ".avi", ".wmv", ".flv", ".ts"}

log = logging.getLogger("rdm.p2p")

TICK_MS = 250
LOCAL_HOLD = 1.0      # s to keep an optimistic local change before re-syncing


def _fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} GB"


def _fmt_eta(s: Optional[float]) -> str:
    if s is None:
        return "?"
    s = int(s)
    return f"{s // 60}:{s % 60:02d}"


# ---------------------------------------------------------------------------
# Thread bridge: SessionEvents (loop thread) → Qt signals (main thread)
# ---------------------------------------------------------------------------

class _Bridge(QObject):
    connected = Signal()
    disconnected = Signal(str)
    users = Signal(list)
    state = Signal(object)
    clip = Signal(object)
    progress = Signal(dict)
    playable = Signal(str, str, bool)
    notice = Signal(str)
    provide_clip = Signal(bool)     # prefetch?
    next_clip = Signal(object)      # ClipMeta or None
    room = Signal(dict, str)        # room settings, who changed them


class _Events(SessionEvents):
    def __init__(self, b: _Bridge):
        self.b = b

    def on_connected(self): self.b.connected.emit()
    def on_disconnected(self, reason): self.b.disconnected.emit(reason)
    def on_users(self, users): self.b.users.emit(users)
    def on_state(self, state): self.b.state.emit(state)
    def on_clip(self, meta): self.b.clip.emit(meta)
    def on_clip_progress(self, snapshot): self.b.progress.emit(snapshot)
    def on_clip_playable(self, cid, path, partial): self.b.playable.emit(cid, path, partial)
    def on_notice(self, text): self.b.notice.emit(text)
    def on_provide_clip(self, prefetch=False): self.b.provide_clip.emit(bool(prefetch))
    def on_next_clip(self, meta): self.b.next_clip.emit(meta)
    def on_room(self, room, by): self.b.room.emit(dict(room), by)


# ---------------------------------------------------------------------------
# Controller
# ---------------------------------------------------------------------------

class P2PController(QObject):
    status = Signal(str)            # short text for the activity log
    _wc_progress = Signal(str, float)        # display name, 0..1
    _wc_done = Signal(object, str, str, str, str, bool)  # session, original, path to share, name, note, prefetch
    _shared = Signal(object, str, str)       # session, clip id, original path

    def __init__(self, window, config_manager):
        super().__init__(window)
        self.w = window                 # VideoPlayer
        self.cfg = config_manager
        self.session: Optional[P2PSession] = None
        self.bridge = _Bridge()
        self.follower = Follower()
        self.current: Optional[ClipMeta] = None
        self._paths: dict[str, tuple[str, bool]] = {}   # clip id -> (path, partial)
        self._loaded: Optional[str] = None               # clip id loaded in mpv
        self._hold_until = 0.0
        self._hold_version = -1
        self._timer = QTimer(self)
        self._timer.setInterval(TICK_MS)
        self._timer.timeout.connect(self._tick)
        self._wc_cancel: dict[bool, threading.Event] = {}   # prefetch? -> cancel flag
        self._originals: dict[str, str] = {}                 # own clip id -> original file
        self._wc_progress.connect(self._on_wc_progress)
        self._wc_done.connect(self._on_wc_done)
        self._shared.connect(self._on_shared)

        b = self.bridge
        b.state.connect(self._on_state)
        b.clip.connect(self._on_clip)
        b.playable.connect(self._on_playable)
        b.provide_clip.connect(self._on_provide_clip)
        b.disconnected.connect(self._on_disconnected)
        b.room.connect(self._on_room)

    # -- lifecycle -------------------------------------------------------
    @property
    def active(self) -> bool:
        return self.session is not None

    @property
    def is_host(self) -> bool:
        return self.session is not None and self.session.is_host

    def _settings(self) -> dict:
        return self.cfg.get("p2p") or {}

    def _new_session(self, name: str) -> P2PSession:
        s = self._settings()
        cache = os.path.join(str(self.cfg.config_dir), "p2p_cache")
        self.follower = Follower()
        self._paths.clear()
        self._originals.clear()
        self._loaded = None
        self.session = P2PSession(name, cache, _Events(self.bridge),
                                  turn_url=s.get("turn_url", ""),
                                  turn_user=s.get("turn_user", ""),
                                  turn_pass=s.get("turn_pass", ""),
                                  share_clips=self.share_clips_enabled,
                                  autoplay=bool(self.w.autoplay_enabled),
                                  guest_clips=self.guest_clips_enabled)
        self._timer.start()
        return self.session

    def host(self, name: str):
        self._new_session(name).start_host().result(5)

    def leave(self):
        self._timer.stop()
        self._cancel_watch_copy()
        if self.session is not None:
            s, self.session = self.session, None
            s.close()
        self.current = None
        self._loaded = None
        self.w._playing_remote_clip = False
        # Autoplay was the round's setting: back to my own.
        self._show_autoplay(bool(self.cfg.get("autoplay")))

    # -- input from the player window (main thread) ----------------------
    def _hold(self):
        st = self.follower.state
        self._hold_version = st.version if st else -1
        self._hold_until = time.monotonic() + LOCAL_HOLD

    def user_toggle(self):
        st = self.follower.state
        p = self.w.player
        if st is not None and st.playing and p is not None:
            pos = float(p.time_pos or 0.0)
            p.pause = True                      # optimistic: stop right away
            self._hold()
            self.session.intent("pause", position=pos)
        else:
            # play is not optimistic: the host schedules a common start time
            self.session.intent("play", position=float(p.time_pos or 0.0) if p else None)

    def user_seek(self, position: float):
        self._hold()                            # local seek already happened
        self.session.intent("seek", position=float(position))

    def user_speed(self, speed: float):
        self.session.intent("speed", speed=float(speed))

    def user_frame_step(self):
        """mpv just stepped one frame (and paused): share that exact spot."""
        self._hold()
        QTimer.singleShot(150, self._send_frame_position)

    def _send_frame_position(self):
        p, st = self.w.player, self.follower.state
        if self.session is None or p is None or st is None:
            return
        pos = p.time_pos
        if pos is None:
            return
        self._hold()
        # While playing: pause there. While paused: an exact seek to the frame.
        self.session.intent("pause" if st.playing else "seek", position=float(pos))

    def user_autoplay(self, on: bool):
        """Auto button / A key: autoplay is a setting of the whole round."""
        self.session.set_autoplay(on)

    def _show_autoplay(self, on: bool):
        """Show the round's autoplay on the player's Auto button (no echo)."""
        self.w.autoplay_enabled = on
        btn = getattr(self.w, "autoplay_btn", None)
        if btn is not None:
            btn.blockSignals(True)
            btn.setChecked(on)
            btn.blockSignals(False)

    def _on_room(self, room: dict, by: str):
        if self.session is None:
            return
        on = bool(room.get("autoplay"))
        if on != bool(self.w.autoplay_enabled) and by:
            who = "Du" if by == self.session.name else by
            self.status.emit(f"🔁 {who}: Autoplay {'an' if on else 'aus'}")
        self._show_autoplay(on)

    def user_next(self):
        self.session.request_next()
        self.status.emit("Nächster Clip angefragt …")

    def on_eof(self):
        if self.is_host and self.session.room.get("autoplay"):
            QTimer.singleShot(300, self.user_next)

    # -- session events --------------------------------------------------
    def _on_state(self, st: PlaybackState):
        if not self.follower.accept(st):
            return
        if st.action in ("play", "pause", "seek", "speed") and st.by and \
                self.session and st.by != self.session.name:
            verb = {"play": "▶ startet", "pause": "⏸ pausiert", "seek": "⏩ spult",
                    "speed": "Tempo"}[st.action]
            self.status.emit(f"{st.by} {verb}" + (f" ({st.speed}x)" if st.action == "speed" else ""))
        if self.w.slow_mo_btn is not None:
            self.w.slow_mo_btn.set_speed(st.speed)
        self._maybe_load()

    def _on_clip(self, meta: ClipMeta):
        self.current = meta
        by = "Du teilst" if self.session and meta.owner == self.session.user_id \
            else f"{meta.owner_name} teilt"
        self.status.emit(f"🎬 {by} {meta.name} ({_fmt_bytes(meta.size)})")
        self.w.video_label.setText(f"⏳ Lädt: {meta.name}")
        self._maybe_load()

    def _on_playable(self, cid: str, path: str, partial: bool):
        self._paths[cid] = (path, partial)
        self._maybe_load()

    def _on_provide_clip(self, prefetch: bool):
        if self.session is None:
            return
        path = self.w.p2p_pick_next_clip()
        if path:
            self._prepare_and_share(path, requested=True, prefetch=prefetch)
        else:
            self.session.no_clip(prefetch)

    def _on_disconnected(self, reason: str):
        self.status.emit(f"⚠ {reason}")

    def share_file(self, path: str):
        """Drag & drop: share this file now (interrupts whatever plays)."""
        if self.session is not None and os.path.isfile(path):
            self._prepare_and_share(path, requested=False, prefetch=False)

    # -- watch copies ----------------------------------------------------
    @property
    def watch_copy_enabled(self) -> bool:
        return bool(self._settings().get("watch_copy", True))

    def set_watch_copy_enabled(self, on: bool):
        self._save_setting("watch_copy", on)

    def _save_setting(self, key: str, on: bool):
        cfg = dict(self._settings())
        cfg[key] = bool(on)
        self.cfg.set("p2p", cfg)

    # -- whose clips the round uses --------------------------------------
    @property
    def share_clips_enabled(self) -> bool:
        """Guest: my library may be used by the round (opt-in, off by default)."""
        return bool(self._settings().get("share_clips", False))

    def set_share_clips_enabled(self, on: bool):
        self._save_setting("share_clips", on)
        if self.session is not None:
            self.session.set_share_clips(on)

    @property
    def guest_clips_enabled(self) -> bool:
        """Host: also use clips of guests who share theirs."""
        return bool(self._settings().get("guest_clips", True))

    def set_guest_clips_enabled(self, on: bool):
        self._save_setting("guest_clips", on)
        if self.session is not None and self.is_host:
            self.session.set_guest_clips(on)

    def _cancel_watch_copy(self, prefetch: Optional[bool] = None):
        """Cancel running encodes (``None``: both kinds)."""
        for kind in ((False, True) if prefetch is None else (prefetch,)):
            ev = self._wc_cancel.pop(kind, None)
            if ev is not None:
                ev.set()

    def _prepare_and_share(self, path: str, requested: bool, prefetch: bool):
        """Share ``path``, shrinking it first if that makes it much faster.

        Runs the check and the encode in a worker thread. A newer share of
        the same kind cancels an encode still running: a drag & drop
        replaces an earlier drop, but never the clip prepared as *next*.
        """
        s = self.session
        if s is None:
            return
        self._cancel_watch_copy(prefetch)
        if not self.watch_copy_enabled:
            self._send(s, path, path, os.path.basename(path), prefetch)
            return
        cancel = threading.Event()
        self._wc_cancel[prefetch] = cancel
        cache = os.path.join(str(self.cfg.config_dir), "p2p_cache")
        name = os.path.basename(path)

        def worker():
            share, shown, note = path, name, ""
            try:
                duration = watchcopy.media_duration(path)
                if watchcopy.needs_watch_copy(path, duration):
                    if requested:
                        s.preparing(prefetch)   # host waits longer for us
                    if not prefetch:
                        self._wc_progress.emit(name, 0.0)
                    copy = watchcopy.make_watch_copy(
                        path, cache, cancel=cancel,
                        progress=None if prefetch else
                        (lambda f: self._wc_progress.emit(name, f)))
                    if copy:
                        share = copy
                        shown = os.path.splitext(name)[0] + ".mp4"
                        note = (f"🗜 {name}: {os.path.getsize(path) / 1e6:.0f} MB → "
                                f"{os.path.getsize(copy) / 1e6:.0f} MB")
            except watchcopy.WatchCopyError as e:
                if cancel.is_set():
                    return              # replaced by a newer share
                note = f"⚠ Verkleinern ging nicht ({e}) — sende Original"
            except Exception as e:  # noqa: BLE001
                log.exception("watch copy failed")
                note = f"⚠ Verkleinern ging nicht ({e}) — sende Original"
            if not cancel.is_set():
                self._wc_done.emit(s, path, share, shown, note, prefetch)

        threading.Thread(target=worker, name="p2p-watchcopy", daemon=True).start()

    def _on_wc_progress(self, name: str, frac: float):
        self.w.video_label.setText(f"🗜 Verkleinere {name} … {int(frac * 100)} %")

    def _on_wc_done(self, session, original: str, path: str, name: str, note: str,
                    prefetch: bool):
        if session is not self.session:
            return                      # left the round meanwhile
        self._wc_cancel.pop(prefetch, None)
        if note:
            self.status.emit(note)
        self._send(session, original, path, name, prefetch)

    def _send(self, session, original: str, path: str, name: str, prefetch: bool):
        fut = session.share_clip(path, name=name, prefetch=prefetch)

        def done(f):
            try:
                meta = f.result()
            except Exception as e:  # noqa: BLE001
                self.status.emit(f"⚠ Teilen fehlgeschlagen: {e}")
                return
            self._shared.emit(session, meta.clip_id, original)
        fut.add_done_callback(done)

    def _on_shared(self, session, clip_id: str, original: str):
        if session is not self.session:
            return
        self._originals[clip_id] = original
        if self._loaded == clip_id:
            self.w.current_video = original     # like/block/move act on the original

    # -- loading + sync --------------------------------------------------
    def _maybe_load(self):
        st = self.follower.state
        if st is None or not st.clip_id or st.clip_id == self._loaded:
            return
        entry = self._paths.get(st.clip_id)
        p = self.w.player
        if entry is None or p is None:
            return
        path, partial = entry
        src = ("appending://" + path) if partial else path
        self._loaded = st.clip_id
        p.play(src)
        p.pause = True
        own = self.current is not None and self.session is not None and \
            self.current.owner == self.session.user_id
        self.w._playing_remote_clip = not own
        # Own clip: like/block/move act on the original, not on a watch copy.
        # (If the share result isn't back yet, _on_shared sets it.)
        self.w.current_video = self._originals.get(st.clip_id, path) if own else path
        name = self.current.name if self.current else os.path.basename(path)
        self.w.video_label.setText(f"▶  {name}")
        self.w._update_navigation_state()

    def _tick(self):
        if self.session is None or self.follower.state is None:
            return
        st = self.follower.state
        if st.clip_id != self._loaded or self.w.player is None:
            return
        if time.monotonic() < self._hold_until and st.version == self._hold_version:
            return
        p = self.w.player
        try:
            dur = p.duration
            if dur and st.position_at(self.session.host_now()) >= dur - 0.1:
                return  # clip is over; leave mpv at its end (host's autoplay moves on)
        except Exception:  # noqa: BLE001
            return
        try:
            status = PlayerStatus(position=p.time_pos, paused=bool(p.pause),
                                  speed=float(p.speed or 1.0),
                                  buffering=bool(p.paused_for_cache))
        except Exception:  # noqa: BLE001  (mpv not ready yet)
            return
        c = self.follower.tick(self.session.host_now(), status)
        try:
            if c.seek is not None:
                p.seek(c.seek, reference="absolute", precision="exact")
            if c.speed is not None:
                p.speed = c.speed
            if c.pause is not None:
                p.pause = c.pause
        except Exception as e:  # noqa: BLE001
            log.debug("apply correction failed: %s", e)


# ---------------------------------------------------------------------------
# Panel
# ---------------------------------------------------------------------------

class P2PPanel(QFrame):
    def __init__(self, controller: P2PController, config_manager, colors: dict, parent=None):
        super().__init__(parent)
        self.c = controller
        self.cfg = config_manager
        self.C = colors
        self._gate_since = 0.0
        self.setFixedWidth(300)
        self.setAcceptDrops(True)
        self.setStyleSheet(f"QFrame {{ background-color: {colors['bg_medium']};"
                           f" border-left: 1px solid {colors['border']}; }}")
        self._build()
        b = controller.bridge
        b.connected.connect(self._on_connected)
        b.disconnected.connect(self._on_disconnected)
        b.users.connect(self._on_users)
        b.progress.connect(self._on_progress)
        b.notice.connect(self.log)
        b.clip.connect(lambda _m: self._show_progress(True))
        b.state.connect(self._on_state)
        b.next_clip.connect(self._on_next_clip)
        b.room.connect(self._on_room)
        controller.status.connect(self.log)

    # -- widgets ---------------------------------------------------------
    def _label(self, text, small=False, color="text_secondary"):
        l = QLabel(text)
        l.setTextFormat(Qt.TextFormat.PlainText)   # names come from other peers
        l.setWordWrap(True)
        l.setStyleSheet(f"color: {self.C[color]}; font-size: {10 if small else 11}px; border: none;")
        return l

    def _btn(self, text, color=None, slot=None):
        b = QPushButton(text)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        bg = color or self.C["bg_light"]
        b.setStyleSheet(f"QPushButton {{ background-color: {bg}; color: {self.C['text_primary']};"
                        f" border: 1px solid {self.C['border']}; border-radius: 6px; padding: 6px; }}"
                        f" QPushButton:disabled {{ color: {self.C['text_muted']}; }}")
        if slot:
            b.clicked.connect(slot)
        return b

    def _check(self, text, checked, slot, tip):
        box = QCheckBox(text)
        box.setChecked(checked)
        box.setToolTip(tip)
        box.setStyleSheet(f"color: {self.C['text_secondary']}; border: none;")
        box.toggled.connect(slot)
        return box

    def _code_box(self, placeholder, read_only=False):
        t = QPlainTextEdit()
        t.setPlaceholderText(placeholder)
        t.setReadOnly(read_only)
        t.setFixedHeight(54)
        t.setStyleSheet(f"QPlainTextEdit {{ background-color: {self.C['bg_dark']}; color: {self.C['text_primary']};"
                        f" border: 1px solid {self.C['border']}; border-radius: 6px; font-size: 10px; }}")
        return t

    def _build(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(6)
        title = QLabel("🎬  Watch Together (P2P)")
        title.setStyleSheet(f"color: {self.C['text_primary']}; font-size: 14px; font-weight: bold; border: none;")
        lay.addWidget(title)

        # --- start view ---
        self.start = QWidget()
        sl = QVBoxLayout(self.start)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.addWidget(self._label("Dein Name"))
        self.name_input = QLineEdit((self.cfg.get("p2p") or {}).get("name", ""))
        self.name_input.setPlaceholderText("Name, den die anderen sehen")
        sl.addWidget(self.name_input)
        sl.addWidget(self._btn("🏠  Runde eröffnen (Host)", self.C["accent_green"], self._host))
        sl.addWidget(self._label("— oder einer Runde beitreten —", small=True))
        self.offer_in = self._code_box("Einladungscode vom Host hier einfügen")
        sl.addWidget(self.offer_in)
        sl.addWidget(self._btn("🔗  Beitreten", self.C["accent_blue"], self._join))
        self.answer_out_box = QWidget()
        al = QVBoxLayout(self.answer_out_box)
        al.setContentsMargins(0, 0, 0, 0)
        al.addWidget(self._label("Schick diesen Antwort-Code an den Host:"))
        self.answer_out = self._code_box("", read_only=True)
        al.addWidget(self.answer_out)
        al.addWidget(self._btn("📋  Kopieren", slot=lambda: self._copy(self.answer_out)))
        al.addWidget(self._label("Warte, bis der Host ihn eingefügt hat …", small=True))
        self.answer_out_box.setVisible(False)
        sl.addWidget(self.answer_out_box)
        lay.addWidget(self.start)

        # --- host invite view ---
        self.invite = QWidget()
        il = QVBoxLayout(self.invite)
        il.setContentsMargins(0, 0, 0, 0)
        il.addWidget(self._btn("➕  Jemanden einladen", self.C["accent_green"], self._make_invite))
        self.invite_out = self._code_box("Einladungscode erscheint hier", read_only=True)
        il.addWidget(self.invite_out)
        il.addWidget(self._btn("📋  Einladung kopieren", slot=lambda: self._copy(self.invite_out)))
        self.answer_in = self._code_box("Antwort-Code des Gastes hier einfügen")
        il.addWidget(self.answer_in)
        il.addWidget(self._btn("✅  Verbinden", self.C["accent_blue"], self._accept))
        self.invite.setVisible(False)
        lay.addWidget(self.invite)

        # --- in-session view ---
        self.session_box = QWidget()
        ss = QVBoxLayout(self.session_box)
        ss.setContentsMargins(0, 0, 0, 0)
        ss.addWidget(self._label("Teilnehmer"))
        self.users_list = QListWidget()
        self.users_list.setFixedHeight(70)
        ss.addWidget(self.users_list)
        self.progress_box = QWidget()
        self.progress_layout = QVBoxLayout(self.progress_box)
        self.progress_layout.setContentsMargins(0, 0, 0, 0)
        self.progress_title = self._label("Clip lädt …", color="text_primary")
        self.progress_layout.addWidget(self.progress_title)
        self._rows: dict[str, tuple[QLabel, QProgressBar]] = {}
        self.skip_btn = self._btn("⏭  Nicht länger warten", self.C["accent_orange"], self._skip_waiting)
        self.skip_btn.setVisible(False)
        self.progress_layout.addWidget(self.skip_btn)
        self.progress_box.setVisible(False)
        ss.addWidget(self.progress_box)
        self.next_label = self._label("", small=True)
        self.next_label.setWordWrap(True)
        self.next_label.setVisible(False)
        ss.addWidget(self.next_label)
        self.wc_box = QCheckBox("Große Clips verkleinern (lädt schneller)")
        self.wc_box.setChecked(self.c.watch_copy_enabled)
        self.wc_box.setToolTip("Clips über ~16 Mbit/s werden vor dem Senden auf 1080p HEVC "
                               "(~6 Mbit/s) umgewandelt. Dein Original bleibt unverändert.")
        self.wc_box.setStyleSheet(f"color: {self.C['text_secondary']}; border: none;")
        self.wc_box.toggled.connect(self.c.set_watch_copy_enabled)
        ss.addWidget(self.wc_box)
        # Host: whose clips the round uses
        self.guest_clips_box = self._check(
            "Auch Clips der Gäste verwenden", self.c.guest_clips_enabled,
            self.c.set_guest_clips_enabled,
            "An: Als Nächstes kommen abwechselnd deine Clips und die der Gäste, "
            "die ihre Clips teilen. Aus: nur deine eigenen Clips.")
        ss.addWidget(self.guest_clips_box)
        # Guest: opt-in to give my clips to the round
        self.share_box = self._check(
            "Meine Clips in die Runde geben", self.c.share_clips_enabled,
            self.c.set_share_clips_enabled,
            "An: Der Host darf als nächsten Clip auch einen aus deinem Clip-Ordner "
            "nehmen. Aus: es werden nur Clips der anderen gezeigt. Drag & Drop geht immer.")
        ss.addWidget(self.share_box)
        self.room_label = self._label("", small=True)
        self.room_label.setVisible(False)
        ss.addWidget(self.room_label)
        ss.addWidget(self._label("📂 Clip hierher ziehen, um ihn sofort zu zeigen", small=True))
        ss.addWidget(self._btn("⏭  Nächster Clip", slot=lambda: self.c.user_next()))
        ss.addWidget(self._btn("🚪  Runde verlassen", self.C["accent_red"], self._leave))
        self.session_box.setVisible(False)
        lay.addWidget(self.session_box)

        lay.addWidget(self._label("Aktivität"))
        self.activity = QListWidget()
        lay.addWidget(self.activity, stretch=1)
        self.error = self._label("", small=True, color="accent_red")
        lay.addWidget(self.error)

    # -- drag & drop -----------------------------------------------------
    @staticmethod
    def _video_path(event) -> Optional[str]:
        md = event.mimeData()
        if not md.hasUrls():
            return None
        for url in md.urls():
            if url.isLocalFile():
                path = url.toLocalFile()
                if os.path.splitext(path)[1].lower() in VIDEO_EXTENSIONS:
                    return path
        return None

    def dragEnterEvent(self, event):
        if self.c.active and self._video_path(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        self.dragEnterEvent(event)

    def dropEvent(self, event):
        path = self._video_path(event) if self.c.active else None
        if path is None:
            event.ignore()
            return
        event.acceptProposedAction()
        self.log(f"📂 Teile {os.path.basename(path)} …")
        self.c.share_file(path)

    # -- helpers ---------------------------------------------------------
    def log(self, text: str):
        if text:
            self.activity.insertItem(0, f"{time.strftime('%H:%M')}  {text}")
            while self.activity.count() > 200:
                self.activity.takeItem(self.activity.count() - 1)

    def _copy(self, box: QPlainTextEdit):
        QGuiApplication.clipboard().setText(box.toPlainText())
        self.log("📋 Code kopiert, jetzt z. B. in Discord einfügen")

    def _name(self) -> str:
        name = self.name_input.text().strip() or "Gast"
        cfg = dict(self.cfg.get("p2p") or {})
        cfg["name"] = name
        self.cfg.set("p2p", cfg)
        return name

    def _err(self, text: str):
        self.error.setText(text)
        if text:
            QTimer.singleShot(8000, lambda: self.error.setText(""))

    def _run(self, fut, done, fail_prefix):
        """Wait for a concurrent Future without blocking the UI."""
        def poll():
            if not fut.done():
                QTimer.singleShot(100, poll)
                return
            try:
                done(fut.result())
            except CodeError as e:
                self._err(str(e))
            except Exception as e:  # noqa: BLE001
                self._err(f"{fail_prefix}: {e}")
        poll()

    # -- actions ---------------------------------------------------------
    def _host(self):
        self.c.host(self._name())
        self.start.setVisible(False)
        self.invite.setVisible(True)
        self.session_box.setVisible(True)
        self._show_role(host=True)
        self.log("🏠 Runde eröffnet. Lade jemanden ein.")

    def _make_invite(self):
        self.invite_out.setPlainText("Code wird erstellt …")
        self._run(self.c.session.create_invite(),
                  lambda code: (self.invite_out.setPlainText(code), self._copy(self.invite_out)),
                  "Einladung fehlgeschlagen")

    def _accept(self):
        code = self.answer_in.toPlainText().strip()
        if not code:
            return
        self.log("🔗 Verbinde …")
        self._run(self.c.session.accept_answer(code),
                  lambda _r: (self.answer_in.clear(), self.invite_out.clear()),
                  "Verbinden fehlgeschlagen (Code abgelaufen oder Netz blockiert)")

    def _join(self):
        code = self.offer_in.toPlainText().strip()
        if not code:
            return
        s = self.c._new_session(self._name())
        self._run(s.join(code), self._show_answer, "Beitreten fehlgeschlagen")

    def _show_answer(self, answer: str):
        self.answer_out.setPlainText(answer)
        self.answer_out_box.setVisible(True)
        self._copy(self.answer_out)

    def _leave(self):
        self.c.leave()
        self.next_label.setVisible(False)
        for w in (self.invite, self.session_box, self.answer_out_box, self.progress_box):
            w.setVisible(False)
        self.start.setVisible(True)
        self.users_list.clear()
        self.log("🚪 Runde verlassen")

    def _skip_waiting(self):
        g_users = list(self._rows.keys())
        for uid in g_users:
            if self.c.session is not None:
                self.c.session.start_without(uid)

    # -- session events --------------------------------------------------
    def _on_connected(self):
        self.start.setVisible(False)
        self.session_box.setVisible(True)
        self._show_role(host=self.c.is_host)
        if not self.c.is_host:
            self.log("✅ Verbunden mit dem Host")

    def _show_role(self, host: bool):
        self.guest_clips_box.setVisible(host)
        self.share_box.setVisible(not host)

    def _on_room(self, room: dict, by: str):
        if self.c.is_host:
            self.room_label.setVisible(False)
            return
        if room.get("guest_clips"):
            text = ("📂 Deine Clips sind mit in der Runde." if self.share_box.isChecked()
                    else "📂 Der Host nimmt auch Clips von Gästen, die sie teilen.")
        else:
            text = "📂 Der Host zeigt nur seine eigenen Clips."
        self.share_box.setEnabled(bool(room.get("guest_clips")))
        self.room_label.setText(text)
        self.room_label.setVisible(True)

    def _on_disconnected(self, reason: str):
        self._err(reason)

    def _on_users(self, users: list):
        self.users_list.clear()
        for u in users:
            share = " · 📂 teilt Clips" if u.get("share") and not u.get("host") else ""
            self.users_list.addItem(("👑 " if u.get("host") else "👤 ") + u["name"] + share)

    def _show_progress(self, on: bool):
        self.progress_box.setVisible(on)
        if on:
            self._gate_since = time.monotonic()
            self.skip_btn.setVisible(False)

    def _on_state(self, st: PlaybackState):
        if st.action == "play" and self.progress_box.isVisible():
            self.progress_box.setVisible(False)

    def _on_next_clip(self, meta):
        if meta is None:
            self.next_label.setVisible(False)
            return
        self.next_label.setText(f"⏭ Als Nächstes: {meta.name} (von {meta.owner_name or '?'}) — lädt im Hintergrund")
        self.next_label.setVisible(True)

    def _on_progress(self, snap: dict):
        names = snap.get("names") or {}
        peers = snap.get("peers") or {}
        if not peers:
            return
        if not self.progress_box.isVisible():
            self._show_progress(True)
        for uid in list(self._rows):
            if uid not in peers:
                lbl, bar = self._rows.pop(uid)
                lbl.deleteLater()
                bar.deleteLater()
        waiting = False
        for uid, p in peers.items():
            if uid not in self._rows:
                lbl = self._label("", small=True, color="text_primary")
                bar = QProgressBar()
                bar.setFixedHeight(8)
                bar.setTextVisible(False)
                idx = self.progress_layout.indexOf(self.skip_btn)
                self.progress_layout.insertWidget(idx, lbl)
                self.progress_layout.insertWidget(idx + 1, bar)
                self._rows[uid] = (lbl, bar)
            lbl, bar = self._rows[uid]
            total = max(1, int(p.get("total") or 1))
            pct = int(100 * int(p.get("received", 0)) / total)
            bar.setValue(pct)
            name = names.get(uid, uid)
            if p.get("ready"):
                text = f"{name}: bereit ✓"
            elif uid in (snap.get("stalled") or []):
                text = f"{name}: hängt bei {pct} % ⚠"
                waiting = True
            else:
                rate = float(p.get("rate") or 0)
                text = f"{name}: {pct} % · {_fmt_bytes(rate)}/s · noch {_fmt_eta(p.get('eta'))}"
                waiting = True
            lbl.setText(text)
        self.skip_btn.setVisible(self.c.is_host and waiting and
                                 time.monotonic() - self._gate_since > 20)
