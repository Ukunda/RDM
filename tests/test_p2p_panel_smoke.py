"""Smoke test: two P2P controllers + panels with a fake mpv, offscreen Qt."""
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

QtWidgets = pytest.importorskip("PySide6.QtWidgets")
from PySide6.QtCore import QCoreApplication  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel, QWidget  # noqa: E402

COLORS = {k: "#000000" for k in ("bg_dark", "bg_medium", "bg_light", "accent_green",
                                   "accent_orange", "accent_blue", "accent_red", "text_primary",
                                   "text_secondary", "text_muted", "border")}


class FakeMpv:
    def __init__(self):
        self.src = None
        self.pause = True
        self.speed = 1.0
        self._pos = None
        self._t = time.time()
        self.duration = 600.0
        self.paused_for_cache = False

    def play(self, src):
        self.src, self._pos, self._t = src, 0.0, time.time()

    @property
    def time_pos(self):
        if self._pos is None:
            return None
        if not self.pause:
            now = time.time()
            self._pos += (now - self._t) * self.speed
            self._t = now
        return self._pos

    def seek(self, pos, reference="absolute", precision="exact"):
        self.time_pos  # advance
        self._pos, self._t = pos, time.time()

    def __setattr__(self, k, v):
        if k == "pause" and "_pos" in self.__dict__ and self._pos is not None:
            self.time_pos
            self.__dict__["_t"] = time.time()
        object.__setattr__(self, k, v)


class FakeCfg:
    def __init__(self, d):
        self.config_dir = d
        self.data = {}

    def get(self, k):
        return self.data.get(k)

    def set(self, k, v):
        self.data[k] = v


class FakeSpeedBtn:
    def set_speed(self, s):
        self.speed = s


class FakeWindow(QWidget):
    def __init__(self, cfg, clip):
        super().__init__()
        self.player = FakeMpv()
        self.autoplay_enabled = False
        self.video_label = QLabel()
        self.slow_mo_btn = FakeSpeedBtn()
        self._playing_remote_clip = False
        self.current_video = None
        self.clip = clip

    def _update_navigation_state(self):
        pass

    def p2p_pick_next_clip(self):
        return self.clip


def pump(app, cond, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_host_and_guest_play_together(tmp_path):
    from p2p_panel import P2PController, P2PPanel
    app = QApplication.instance() or QApplication([])
    clip = tmp_path / "clip.bin"
    clip.write_bytes(os.urandom(500_000))
    w = {}
    for n in ("H", "G"):
        cfg = FakeCfg(str(tmp_path / n))
        cfg.data["p2p"] = {"share_clips": True}   # G gives its clips to the round
        win = FakeWindow(cfg, str(clip) if n == "G" else None)
        ctl = P2PController(win, cfg)
        panel = P2PPanel(ctl, cfg, COLORS, win)
        panel.name_input.setText(n)
        w[n] = (win, ctl, panel)
    H, G = w["H"], w["G"]
    try:
        # stun off for the test
        import p2p.peer as peer
        peer.DEFAULT_STUN[:] = []
        H[2]._host()
        H[2]._make_invite()
        assert pump(app, lambda: H[2].invite_out.toPlainText().startswith("RCP1-"))
        G[2].offer_in.setPlainText(H[2].invite_out.toPlainText())
        G[2]._join()
        assert pump(app, lambda: G[2].answer_out.toPlainText().startswith("RCP1-"))
        H[2].answer_in.setPlainText(G[2].answer_out.toPlainText())
        H[2]._accept()
        assert pump(app, lambda: H[2].users_list.count() == 2 and G[2].users_list.count() == 2)

        # Guest presses "next": host asks round-robin; G provides (H has nothing).
        H[0].clip = None
        G[1].user_next()
        assert pump(app, lambda: H[0].player.src is not None and G[0].player.src is not None, 40)
        # Both start playing together once everybody has it.
        assert pump(app, lambda: not H[0].player.pause and not G[0].player.pause, 20)
        pump(app, lambda: False, 2)
        dh, dg = H[0].player.time_pos, G[0].player.time_pos
        assert abs(dh - dg) < 0.15, (dh, dg)

        # Guest pauses → host pauses too, same position.
        G[1].user_toggle()
        assert pump(app, lambda: H[0].player.pause and G[0].player.pause, 10)
        pump(app, lambda: False, 1.5)
        assert abs(H[0].player.time_pos - G[0].player.time_pos) < 0.1
        assert "pausiert" in " ".join(H[2].activity.item(i).text() for i in range(H[2].activity.count()))

        # Host drags in another clip while the first one is loaded → it wins.
        first = H[0].player.src
        clip2 = tmp_path / "dropped.bin"
        clip2.write_bytes(os.urandom(400_000))
        H[1].share_file(str(clip2))
        assert pump(app, lambda: H[0].player.src not in (None, first)
                    and G[0].player.src not in (None, first), 30)
        assert pump(app, lambda: not H[0].player.pause and not G[0].player.pause, 20)
        assert H[0].current_video == str(clip2) and not H[0]._playing_remote_clip
        assert G[0]._playing_remote_clip
    finally:
        H[1].leave()
        G[1].leave()
