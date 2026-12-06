"""Watch copies (PyAV re-encode) and the host waiting while one is made."""
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

av = pytest.importorskip("av")
from p2p import watchcopy as wc  # noqa: E402
from p2p.session import P2PSession, SessionEvents  # noqa: E402


def make_clip(path, seconds=2, w=1280, h=1440, mkv=False):
    """Tall test clip (h > 1080 so it gets scaled) with audio."""
    vin = av.open(f"testsrc2=s={w}x{h}:r=30:d={seconds}", format="lavfi")
    ain = av.open(f"sine=f=440:d={seconds}:sample_rate=48000", format="lavfi")
    out = av.open(str(path), "w")
    vs = out.add_stream("libx264", rate=30)
    vs.width, vs.height, vs.pix_fmt = w, h, "yuv420p"
    vs.codec_context.options = {"preset": "ultrafast", "qp": "0"}   # big on purpose
    a = out.add_stream("libopus" if mkv else "aac", rate=48000)
    for f in vin.decode(video=0):
        out.mux(vs.encode(f))
    out.mux(vs.encode(None))
    for f in ain.decode(audio=0):
        f.pts = None
        out.mux(a.encode(f))
    out.mux(a.encode(None))
    out.close()


@pytest.fixture
def small_limits(monkeypatch):
    monkeypatch.setattr(wc, "MIN_SIZE", 0)
    monkeypatch.setattr(wc, "MAX_BITRATE", 1_000_000)


def test_small_file_is_sent_as_is(tmp_path):
    p = tmp_path / "tiny.mp4"
    make_clip(p, seconds=1, w=320, h=240)
    assert wc.make_watch_copy(str(p), str(tmp_path / "cache")) is None


@pytest.mark.parametrize("mkv", [False, True])
def test_watch_copy_is_smaller_scaled_and_reused(tmp_path, small_limits, mkv):
    src = tmp_path / ("clip.mkv" if mkv else "clip.mp4")
    make_clip(src, mkv=mkv)
    seen = []
    dst = wc.make_watch_copy(str(src), str(tmp_path / "cache"), progress=seen.append)
    assert dst and os.path.getsize(dst) < os.path.getsize(src)
    assert seen and seen[-1] == 1.0
    with av.open(dst) as c:
        v = c.streams.video[0]
        assert v.height == 1080 and v.width % 2 == 0
        assert len(c.streams.audio) == 1 and c.streams.audio[0].codec_context.name == "aac"
        assert abs(c.duration / 1e6 - 2.0) < 0.3
    streamable, duration = wc.probe_media(dst)
    assert streamable and duration and abs(duration - 2.0) < 0.3
    # Second call reuses the copy.
    mtime = os.path.getmtime(dst)
    assert wc.make_watch_copy(str(src), str(tmp_path / "cache")) == dst
    assert os.path.getmtime(dst) == mtime


def test_cancel_leaves_no_file(tmp_path, small_limits):
    src = tmp_path / "clip.mp4"
    make_clip(src, seconds=3)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(wc.WatchCopyError):
        wc.make_watch_copy(str(src), str(tmp_path / "cache"), cancel=cancel)
    assert not os.listdir(tmp_path / "cache" / "watch")


class Rec(SessionEvents):
    def __init__(self):
        self.notices = []
        self.asked = threading.Event()

    def on_provide_clip(self, prefetch=False):
        self.asked.set()

    def on_notice(self, text):
        self.notices.append(text)


def test_host_waits_longer_while_clip_is_prepared(tmp_path, monkeypatch):
    import p2p.session as session
    monkeypatch.setattr(session, "PROVIDE_TIMEOUT", 0.3)
    ev = Rec()
    s = P2PSession("H", str(tmp_path / "c"), ev, stun=[])
    try:
        s.start_host().result(5)
        s.request_next().result(5)
        assert ev.asked.wait(5)
        s.preparing().result(5)
        time.sleep(1.0)       # well past PROVIDE_TIMEOUT
        assert any("bereitet" in n for n in ev.notices)
        assert not any("Niemand" in n for n in ev.notices)
    finally:
        s.close()
