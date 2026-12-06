"""Prefetch, drag & drop priority, and input validation against bad peers."""
import base64
import json
import math
import os
import sys
import threading
import time
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

import p2p.session as session_mod  # noqa: E402
from p2p import codes  # noqa: E402
from p2p.clips import BadMeta, ClipMeta, ClipStore, safe_name  # noqa: E402
from p2p.peer import PeerLink  # noqa: E402
from p2p.session import P2PSession, SessionEvents  # noqa: E402
from p2p.sync_core import (Follower, HostAuthority, Intent, PlaybackState,  # noqa: E402
                           PlayerStatus)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

class Rec(SessionEvents):
    def __init__(self):
        self.clips, self.nexts, self.notices = [], [], []
        self.users = []
        self.connected = threading.Event()
        self.provide = None

    def on_connected(self):
        self.connected.set()

    def on_users(self, users):
        self.users = users

    def on_clip(self, meta):
        self.clips.append(meta)

    def on_next_clip(self, meta):
        self.nexts.append(meta)

    def on_notice(self, text):
        self.notices.append(text)

    def on_provide_clip(self, prefetch=False):
        if self.provide:
            self.provide(prefetch)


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


def on_loop(s, coro):
    return s._lt.submit(coro).result(10)


@pytest.fixture
def trio(tmp_path, monkeypatch):
    """Host H + guests A, B, each with a few files; everyone answers requests."""
    monkeypatch.setattr(session_mod, "LOAD_COOLDOWN", 0.3)
    ev = {n: Rec() for n in ("H", "A", "B")}
    s = {n: P2PSession(n, str(tmp_path / f"cache_{n}"), ev[n], stun=[], share_clips=True)
         for n in ev}
    files = {n: [] for n in ev}
    for n in ev:
        for i in range(6):
            f = tmp_path / f"{n}{i}.bin"
            f.write_bytes(os.urandom(1_500_000) + f"{n}{i}".encode())
            files[n].append(str(f))

    def provider(n):
        def provide(prefetch):
            if files[n]:
                s[n].share_clip(files[n].pop(0), prefetch=prefetch)
            else:
                s[n].no_clip(prefetch)
        return provide

    for n in ev:
        ev[n].provide = provider(n)
    s["H"].start_host().result(5)
    connect(s["H"], s["A"])
    connect(s["H"], s["B"])
    assert wait(lambda: len(ev["H"].users) == 3)
    yield s, ev, files, tmp_path
    for x in s.values():
        x.close()


def have_all(sess, meta):
    if meta.owner == sess.user_id:
        return True
    cf = sess.store.get(meta.clip_id)
    return cf is not None and cf.complete


# ---------------------------------------------------------------------------
# prefetch
# ---------------------------------------------------------------------------

def test_next_clip_is_prefetched_and_promoted(trio):
    s, ev, files, _ = trio
    s["A"].request_next()
    assert wait(lambda: s["H"].gate is not None and s["H"].gate.started, 20)
    first = s["H"].current
    # Host reserves a next clip; everyone learns it and downloads it.
    assert wait(lambda: all(x.next_meta is not None for x in s.values()), 20)
    nxt = s["H"].next_meta
    assert nxt.clip_id != first.clip_id
    assert all(x.next_meta.clip_id == nxt.clip_id for x in s.values())
    assert wait(lambda: all(have_all(x, nxt) for x in s.values()), 20)
    # Next → the reserved clip starts, without asking anyone again.
    time.sleep(0.4)
    s["B"].request_next()
    assert wait(lambda: s["H"].current is not None and s["H"].current.clip_id == nxt.clip_id, 10)
    assert wait(lambda: s["H"].gate.started, 5)
    # ... and the one after that is reserved again.
    assert wait(lambda: s["H"].next_meta is not None and s["H"].next_meta.clip_id != nxt.clip_id, 20)


def test_drop_replaces_current_but_keeps_next(trio):
    s, ev, files, tmp_path = trio
    s["A"].request_next()
    assert wait(lambda: s["H"].next_meta is not None, 20)
    nxt = s["H"].next_meta
    time.sleep(0.4)
    dropped = tmp_path / "dropped.bin"
    dropped.write_bytes(os.urandom(800_000))
    meta = s["B"].share_clip(str(dropped)).result(10)
    assert wait(lambda: all(x.current and x.current.clip_id == meta.clip_id for x in s.values()), 10)
    assert s["H"].next_meta.clip_id == nxt.clip_id
    assert wait(lambda: all(have_all(x, meta) for x in s.values()), 20)


def test_drop_while_a_clip_is_still_loading_wins(tmp_path, monkeypatch):
    monkeypatch.setattr(session_mod, "LOAD_COOLDOWN", 0.0)
    hold = {"on": True}

    class SlowGate(session_mod.ReadyGate):          # first clip never gets ready
        def all_ready(self):
            return not hold["on"] and super().all_ready()

    monkeypatch.setattr(session_mod, "ReadyGate", SlowGate)
    s = P2PSession("H", str(tmp_path / "c"), Rec(), stun=[])
    try:
        s.start_host().result(5)
        a, b = tmp_path / "a.bin", tmp_path / "b.bin"
        a.write_bytes(os.urandom(100_000))
        b.write_bytes(os.urandom(100_000))
        ma = s.share_clip(str(a)).result(5)
        assert not s.gate.started               # still loading
        time.sleep(1.0)
        assert not s.gate.started
        mb = s.share_clip(str(b)).result(5)
        assert s.current.clip_id == mb.clip_id != ma.clip_id
        hold["on"] = False
        assert wait(lambda: s.gate.started and s.gate.clip_id == mb.clip_id, 5)
    finally:
        s.close()


def test_owner_file_gone_drops_reservation(trio, monkeypatch):
    s, ev, files, _ = trio
    real = session_mod._read_range
    gone = set()

    def flaky(path, offset, length):
        if path in gone:
            raise OSError("gone")
        return real(path, offset, length)

    monkeypatch.setattr(session_mod, "_read_range", flaky)
    monkeypatch.setattr(session_mod, "READ_RETRIES", 2)
    # Every guest's clips are "deleted" before anyone can read them.
    gone.update(files["A"] + files["B"])
    s["H"].request_next()
    assert wait(lambda: s["H"].gate is not None and s["H"].gate.started, 20)
    # Whatever got reserved from A/B is dropped again; a host clip may stay.
    end = time.time() + 15
    while time.time() < end:
        nm = s["H"].next_meta
        if nm is not None and nm.owner == s["H"].user_id:
            break
        time.sleep(0.1)
    nm = s["H"].next_meta
    assert nm is None or nm.owner == s["H"].user_id


# ---------------------------------------------------------------------------
# validation (bad peers)
# ---------------------------------------------------------------------------

GOOD = {"clip_id": "0" * 32, "name": "x.mp4", "size": 10, "owner": "abc"}


@pytest.mark.parametrize("bad", [
    {"clip_id": "../../../evil"}, {"clip_id": "A" * 32}, {"clip_id": "0" * 33},
    {"clip_id": 5}, {"size": 0}, {"size": -1}, {"size": 10 ** 13}, {"size": "x"},
    {"size": None},
])
def test_bad_clip_meta_is_rejected(bad):
    with pytest.raises(BadMeta):
        ClipMeta.from_msg({**GOOD, **bad})
    with pytest.raises(BadMeta):
        ClipMeta.from_msg("not a dict")


def test_clip_meta_is_sanitized(tmp_path):
    m = ClipMeta.from_msg({**GOOD, "name": "..\\..\\Startup\\evil.exe", "duration": float("nan"),
                           "owner_name": "x" * 500})
    assert m.name == "evil.exe" and m.duration is None and len(m.owner_name) == 40
    store = ClipStore(str(tmp_path / "cache"))
    cf = store.ensure_incoming(m)
    assert os.path.dirname(cf.path) == str(tmp_path / "cache")
    assert cf.path.endswith(".bin.part")          # .exe is not a video extension
    assert safe_name("a/b/c:d?.mp4") == "c_d_.mp4"
    assert safe_name("") == "clip"


def test_zip_bomb_code_is_rejected():
    raw = json.dumps({"k": "offer", "s": "a" * 5_000_000}).encode()
    code = codes.PREFIX + base64.urlsafe_b64encode(zlib.compress(raw, 9)).decode().rstrip("=")
    assert len(code) < codes.MAX_CODE_CHARS
    with pytest.raises(codes.CodeError):
        codes.decode(code)
    with pytest.raises(codes.CodeError):
        codes.decode(codes.PREFIX + "A" * 50_000)


@pytest.mark.parametrize("val", ["nan", "inf", "-inf", 1e12, -5, "x", True])
def test_bad_numbers_in_intents_are_dropped(val):
    pos = float(val) if isinstance(val, str) and val in ("nan", "inf", "-inf") else val
    it = Intent.from_msg({"kind": "seek", "position": pos, "speed": pos})
    assert it.position is None or (math.isfinite(it.position) and it.position >= 0)
    assert it.speed is None or 0.1 <= it.speed <= 4.0
    host = HostAuthority()
    host.apply(it)
    st = host.state
    assert math.isfinite(st.position) and math.isfinite(st.speed)


def test_bad_state_from_host_is_sanitized():
    st = PlaybackState.from_msg({"version": "x", "position": float("inf"), "speed": 1000,
                                 "anchor": float("nan"), "clip_id": ["x"], "by": "y" * 99})
    assert st.version == 0 and st.position == 0.0 and st.speed == 1.0
    assert st.anchor == 0.0 and st.clip_id is None and len(st.by) == 40


def test_guest_cannot_take_over_another_users_id(tmp_path):
    ev = {n: Rec() for n in ("H", "A", "B")}
    s = {n: P2PSession(n, str(tmp_path / n), ev[n], stun=[]) for n in ev}
    try:
        s["B"].user_id = s["A"].user_id = "deadbeef"     # B pretends to be A
        s["H"].start_host().result(5)
        connect(s["H"], s["A"])
        assert ev["A"].connected.wait(20)
        connect(s["H"], s["B"])
        assert ev["B"].connected.wait(20)
        assert wait(lambda: len(s["H"].users) == 3)
        assert s["B"].user_id != "deadbeef"               # host gave B a new id
        assert s["H"].links["deadbeef"].peer_name == "A"
    finally:
        for x in s.values():
            x.close()


def test_data_only_accepted_from_the_peer_we_asked(tmp_path):
    s = P2PSession("A", str(tmp_path / "c"), Rec(), stun=[])
    try:
        meta = ClipMeta(clip_id="3" * 32, name="a.mp4", size=5000, owner="other")
        s.store.ensure_incoming(meta)

        class Link:
            pass

        source, intruder = Link(), Link()
        s._sources[meta.clip_id] = source
        chunk = session_mod._HDR.pack(session_mod._KIND_DATA, bytes.fromhex(meta.clip_id), 0) \
            + b"X" * 1000
        on_loop(s, s._on_binary(intruder, chunk))
        assert s.store.get(meta.clip_id).received == 0
        on_loop(s, s._on_binary(source, chunk))
        assert s.store.get(meta.clip_id).received == 1000
    finally:
        s.close()


def test_file_requests_only_for_current_or_next(trio):
    s, ev, files, _ = trio
    s["H"].request_next()
    assert wait(lambda: s["H"].gate is not None and s["H"].gate.started, 20)
    h = s["H"]
    link_b = h.links[s["B"].user_id]
    old = ClipMeta(clip_id="1" * 32, name="old.bin", size=100, owner=h.user_id)
    h.store.add_local(old, files["H"][-1])
    cur_key = (id(link_b), h.current.clip_id)
    before = h._serve_tasks.get(cur_key)
    for req in ({"clip_id": old.clip_id, "offset": 0},          # not current/next
                {"clip_id": "../x", "offset": 0},                # not a clip id
                {"clip_id": h.current.clip_id, "offset": -5},    # bad offset
                {"clip_id": h.current.clip_id, "offset": "0"},   # wrong type is ok as int...
                {"clip_id": h.current.clip_id, "offset": 10 ** 15}):  # ... but past the end
        if req["offset"] == "0":
            continue
        on_loop(h, h._host_message(link_b, "file_request", req))
    assert all(k[1] != old.clip_id for k in h._serve_tasks)
    assert h._serve_tasks.get(cur_key) is before                # nothing restarted


def test_write_never_goes_past_the_end(tmp_path):
    import asyncio
    store = ClipStore(str(tmp_path))
    meta = ClipMeta(clip_id="2" * 32, name="a.mp4", size=10, owner="x")
    store.ensure_incoming(meta)
    asyncio.run(store.write_chunk(meta.clip_id, 0, b"y" * 100))
    cf = store.get(meta.clip_id)
    assert cf.complete and os.path.getsize(cf.path) == 10
    store.close()


def test_cache_prune_keeps_current_and_ignores_other_files(tmp_path):
    store = ClipStore(str(tmp_path))
    ids = [c * 32 for c in "abcd"]
    for i, cid in enumerate(ids):
        p = tmp_path / f"{cid}.mp4"
        p.write_bytes(b"0" * 1000)
        os.utime(p, (1000 + i, 1000 + i))
    (tmp_path / "notes.txt").write_bytes(b"0" * 5000)
    store.prune(keep={ids[0]}, limit=1500)
    left = sorted(os.listdir(tmp_path))
    assert f"{ids[0]}.mp4" in left and f"{ids[3]}.mp4" in left and "notes.txt" in left
    assert f"{ids[1]}.mp4" not in left and f"{ids[2]}.mp4" not in left


def test_control_message_flood_is_dropped():
    link = object.__new__(PeerLink)
    link.peer_name, link._rate_window, link._rate_count = "x", 0.0, 0
    flags = [link._flooding() for _ in range(150)]
    assert flags[:100] == [False] * 100 and all(flags[100:])


# ---------------------------------------------------------------------------
# sync fixes
# ---------------------------------------------------------------------------

def test_seek_is_anchored_now_not_in_the_future():
    t = [1000.0]
    host = HostAuthority(clock=lambda: t[0])
    host.load_clip("c", by="x")
    host.start_clip()
    t[0] += 5
    st = host.apply(Intent("seek", base_version=host.state.version, position=30.0))
    assert st.anchor == t[0] and st.position_at(t[0]) == 30.0


def test_frame_step_while_paused_is_applied_exactly():
    f = Follower()
    f.accept(PlaybackState(version=1, clip_id="c", playing=False, position=10.0, action="pause"))
    assert f.tick(0, PlayerStatus(position=10.0, paused=True, speed=1.0)).seek is None
    # One frame (~16 ms) — smaller than the normal tolerance, still applied.
    f.accept(PlaybackState(version=2, clip_id="c", playing=False, position=10.016, action="seek"))
    c = f.tick(0, PlayerStatus(position=10.0, paused=True, speed=1.0))
    assert c.seek == 10.016
    # Applied once; no seeking back and forth afterwards.
    assert f.tick(0, PlayerStatus(position=10.016, paused=True, speed=1.0)).seek is None


def test_next_pressed_while_next_is_prepared_falls_back_to_now(tmp_path, monkeypatch):
    monkeypatch.setattr(session_mod, "LOAD_COOLDOWN", 0.0)
    ev = Rec()
    s = P2PSession("H", str(tmp_path / "c"), ev, stun=[])
    asked = []
    clip2 = tmp_path / "two.bin"
    clip2.write_bytes(os.urandom(50_000))
    ev.provide = lambda prefetch: asked.append(prefetch) if prefetch else \
        s.share_clip(str(clip2))
    try:
        s.start_host().result(5)
        one = tmp_path / "one.bin"
        one.write_bytes(os.urandom(50_000))
        s.share_clip(str(one)).result(5)
        assert wait(lambda: asked == [True], 5)          # host asks itself for a next clip
        s.request_next().result(5)                      # ... Next while it is "prepared"
        assert s._promote_on_arrival
        s.no_clip(prefetch=True).result(5)              # ... and then there is none
        assert wait(lambda: s.current is not None and s.current.name == "two.bin", 5)
    finally:
        s.close()


def test_peer_names_cannot_carry_html():
    from p2p.clips import clean_text
    assert clean_text("<b>Bob</b>\x00\n") == "bBob/b"
    m = ClipMeta.from_msg({**GOOD, "owner_name": "<img src=x>"})
    assert "<" not in m.owner_name and ">" not in m.owner_name
    st = PlaybackState.from_msg({"by": "<a href='x'>y</a>"})
    assert "<" not in st.by
