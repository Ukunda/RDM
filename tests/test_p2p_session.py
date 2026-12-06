"""End-to-end test: host + 2 guests over real WebRTC (loopback, no STUN)."""

import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from p2p.session import P2PSession, SessionEvents  # noqa: E402


class Rec(SessionEvents):
    def __init__(self):
        self.states = []
        self.playable = {}
        self.progress = []
        self.notices = []
        self.users = []
        self.connected = threading.Event()
        self.provide = None
        self.clips = []

    def on_provide_clip(self, prefetch=False):
        if self.provide:
            self.provide(prefetch)

    def on_clip(self, meta):
        self.clips.append(meta)

    def on_connected(self):
        self.connected.set()

    def on_users(self, users):
        self.users = users

    def on_state(self, state):
        self.states.append(state)

    def on_clip_playable(self, clip_id, path, partial):
        self.playable[clip_id] = (path, partial)

    def on_clip_progress(self, snap):
        self.progress.append(snap)

    def on_notice(self, text):
        self.notices.append(text)


def wait(cond, timeout=30.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def connect(host, guest):
    offer = host.create_invite().result(20)
    answer = guest.join(offer).result(20)
    host.accept_answer(answer).result(40)


def test_three_peers_share_clip_and_stay_in_sync(tmp_path):
    ev = {n: Rec() for n in ("H", "A", "B")}
    s = {n: P2PSession(n, str(tmp_path / f"cache_{n}"), ev[n], stun=[]) for n in ev}
    try:
        s["H"].start_host().result(5)
        connect(s["H"], s["A"])
        connect(s["H"], s["B"])
        assert ev["A"].connected.wait(20) and ev["B"].connected.wait(20)
        assert wait(lambda: len(ev["H"].users) == 3)
        assert wait(lambda: s["A"].clock.synced and s["B"].clock.synced)

        # Guest A shares a 3 MB clip → relayed via host to B.
        data = os.urandom(3 * 1024 * 1024 + 123)
        src = tmp_path / "clip.bin"
        src.write_bytes(data)
        meta = s["A"].share_clip(str(src)).result(10)

        for n in ("H", "B"):
            assert wait(lambda n=n: meta.clip_id in ev[n].playable, 60), n
            path, partial = ev[n].playable[meta.clip_id]
            assert not partial
            assert wait(lambda p=path: open(p, "rb").read() == data, 10), n

        # Gate opened → everyone gets the same "playing" state.
        assert wait(lambda: all(ev[n].states and ev[n].states[-1].playing for n in ev), 20)
        v = s["H"].state.version
        assert all(s[n].state.version == v for n in ev)
        # Everybody saw progress for the clip.
        assert ev["B"].progress and ev["H"].progress

        # A and B press pause at (nearly) the same time → exactly one change.
        s["A"].intent("pause", position=1.0)
        s["B"].intent("pause", position=1.0)
        assert wait(lambda: all(not s[n].state.playing for n in ev))
        time.sleep(1.5)
        assert s["H"].state.version == v + 1
        assert all(s[n].state == s["H"].state for n in ev)

        # A presses play while B seeks → all end on identical state.
        s["A"].intent("play")
        s["B"].intent("seek", position=42.0)
        time.sleep(1.5)
        final = s["H"].state
        assert all(s[n].state == final for n in ev)
        assert final.playing and final.position == 42.0

        # Clock offset (same machine) should be ~0.
        assert abs(s["A"].clock.offset) < 0.05
    finally:
        for x in s.values():
            x.close()


def test_codes_roundtrip_and_errors():
    from p2p import codes
    import pytest
    c = codes.encode("offer", "v=0\r\na=ssrc:1 x\r\na=ice-ufrag:abc\r\n", i="x1")
    d = codes.decode(c[:20] + "\n" + c[20:])  # line break from chat app
    assert d["k"] == "offer" and "a=ice-ufrag:abc" in d["s"] and "ssrc" not in d["s"]
    with pytest.raises(codes.CodeError):
        codes.decode("hallo")
    with pytest.raises(codes.CodeError):
        codes.decode(c[:-10])


def test_next_clip_rotates_over_contributors(tmp_path):
    ev = {n: Rec() for n in ("H", "A", "B")}
    s = {n: P2PSession(n, str(tmp_path / f"cache_{n}"), ev[n], stun=[], share_clips=True)
         for n in ev}
    files = {}
    for n in ev:
        f = tmp_path / f"{n}.bin"
        f.write_bytes(os.urandom(200_000) + n.encode())
        files[n] = str(f)
    ev["H"].provide = lambda pf: s["H"].share_clip(files["H"], prefetch=pf)
    ev["A"].provide = lambda pf: s["A"].no_clip(pf)          # A has nothing left
    ev["B"].provide = lambda pf: s["B"].share_clip(files["B"], prefetch=pf)
    try:
        s["H"].start_host().result(5)
        connect(s["H"], s["A"])
        connect(s["H"], s["B"])
        assert wait(lambda: len(ev["H"].users) == 3)
        owners = []
        for _ in range(3):
            n_before = len(ev["H"].clips)
            s["A"].request_next()
            assert wait(lambda: len(ev["H"].clips) > n_before, 20)
            owners.append(ev["H"].clips[-1].owner_name)
            assert wait(lambda: s["H"].gate.started, 20)
            time.sleep(2.1)  # cooldown
        assert "A" not in owners
        assert set(owners) == {"H", "B"}
        # every peer ends on the same clip and state
        assert wait(lambda: all(s[n].state == s["H"].state for n in ev))
    finally:
        for x in s.values():
            x.close()
