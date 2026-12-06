"""Room settings: shared autoplay, the host's "guest clips" switch and the
guests' opt-in to share their own clips."""
import os
import time

import pytest

import p2p.session as session_mod
from p2p.session import P2PSession

from test_prefetch_and_safety import Rec, connect, wait


class RoomRec(Rec):
    def __init__(self):
        super().__init__()
        self.rooms = []
        self.asked = []

    def on_room(self, room, by):
        self.rooms.append((room, by))


@pytest.fixture
def room(tmp_path, monkeypatch):
    """Host H, guest A (shares clips), guest B (does not share)."""
    monkeypatch.setattr(session_mod, "LOAD_COOLDOWN", 0.0)
    ev = {n: RoomRec() for n in ("H", "A", "B")}
    share = {"H": False, "A": True, "B": False}   # host's own flag doesn't matter
    s = {n: P2PSession(n, str(tmp_path / f"c_{n}"), ev[n], stun=[], share_clips=share[n])
         for n in ev}
    files = {n: [] for n in ev}
    for n in ev:
        for i in range(8):
            f = tmp_path / f"{n}{i}.bin"
            f.write_bytes(os.urandom(60_000) + f"{n}{i}".encode())
            files[n].append(str(f))

    def provider(n):
        def provide(prefetch):
            ev[n].asked.append(prefetch)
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
    yield s, ev
    for x in s.values():
        x.close()


def _owners_of_next_clips(s, ev, n=4):
    owners = []
    for _ in range(n):
        before = len(ev["H"].clips)
        s["H"].request_next().result(5)
        assert wait(lambda: len(ev["H"].clips) > before, 20)
        owners.append(ev["H"].clips[-1].owner_name)
        assert wait(lambda: s["H"].gate is not None and s["H"].gate.started, 20)
        time.sleep(0.3)
    return owners


def test_guest_without_opt_in_is_never_asked(room):
    s, ev = room
    owners = _owners_of_next_clips(s, ev)
    assert "B" not in owners and ev["B"].asked == []
    assert {"H", "A"} <= set(owners)
    users = {u["name"]: u for u in ev["B"].users}
    assert users["A"]["share"] and not users["B"]["share"]


def test_host_can_use_only_own_clips(room):
    s, ev = room
    s["H"].set_guest_clips(False).result(5)
    assert wait(lambda: s["A"].room["guest_clips"] is False)
    owners = _owners_of_next_clips(s, ev, 3)
    assert set(owners) == {"H"} and ev["A"].asked == []
    # switched back on: A's clips come back into the rotation
    s["H"].set_guest_clips(True).result(5)
    owners = _owners_of_next_clips(s, ev, 3)
    assert "A" in owners


def test_guest_can_opt_in_and_out_during_the_round(room):
    s, ev = room
    s["B"].set_share_clips(True).result(5)
    assert wait(lambda: s["H"]._sharing.get(s["B"].user_id) is True)
    assert wait(lambda: any(u["name"] == "B" and u["share"] for u in ev["A"].users))
    owners = _owners_of_next_clips(s, ev, 4)
    assert "B" in owners
    s["B"].set_share_clips(False).result(5)
    assert wait(lambda: s["H"]._sharing.get(s["B"].user_id) is False)
    asked_before = len(ev["B"].asked)
    _owners_of_next_clips(s, ev, 3)
    assert len(ev["B"].asked) == asked_before


def test_autoplay_is_shared_and_any_guest_can_switch_it(room):
    s, ev = room
    assert all(s[n].room["autoplay"] is False for n in s)
    s["B"].set_autoplay(True).result(5)
    assert wait(lambda: all(s[n].room["autoplay"] for n in s))
    assert ev["A"].rooms[-1][1] == "B"          # everyone sees who switched it
    s["A"].set_autoplay(False).result(5)
    assert wait(lambda: not any(s[n].room["autoplay"] for n in s))


def test_guest_cannot_change_whose_clips_are_used(room):
    s, ev = room
    s["A"]._lt.submit(s["A"]._set_room({"guest_clips": False})).result(5)
    time.sleep(0.5)
    assert s["H"].room["guest_clips"] is True


def test_room_reaches_a_guest_joining_later(tmp_path):
    ev = {n: RoomRec() for n in ("H", "C")}
    s = {n: P2PSession(n, str(tmp_path / f"c_{n}"), ev[n], stun=[],
                       autoplay=True, guest_clips=False) for n in ev}
    try:
        s["H"].start_host().result(5)
        connect(s["H"], s["C"])
        assert wait(lambda: s["C"].room == {"autoplay": True, "guest_clips": False})
    finally:
        for x in s.values():
            x.close()
