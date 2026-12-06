"""Tests for p2p.sync_core — the cases that cause desyncs in the old design."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from p2p.sync_core import (  # noqa: E402
    START_DELAY, ClockSync, Follower, HostAuthority, Intent, PeerProgress,
    PlaybackState, PlayerStatus, ReadyGate, can_play_without_stall,
)


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def started_host():
    clk = FakeClock()
    host = HostAuthority(clock=clk)
    host.load_clip("c1", by="host")
    host.start_clip()
    clk.t += 10
    return host, clk


# --- HostAuthority: concurrent inputs -------------------------------------

def test_two_pauses_at_once_give_one_change():
    host, _ = started_host()
    v = host.state.version
    a = host.apply(Intent("pause", base_version=v, position=10.0, user="A"))
    b = host.apply(Intent("pause", base_version=v, position=10.1, user="B"))
    assert a is not None and b is None
    assert host.state.playing is False
    assert host.state.version == v + 1


def test_play_and_pause_crossing_end_in_one_state_for_everyone():
    host, clk = started_host()
    v = host.state.version
    # A pauses, B (still seeing v) presses pause too, then C presses play.
    host.apply(Intent("pause", base_version=v, position=10.0, user="A"))
    host.apply(Intent("play", base_version=v, position=3.0, user="C"))
    st = host.state
    # C's view was stale → C's old position is not trusted, no jump back.
    assert st.playing is True
    assert abs(st.position - 10.0) < 0.01
    # Every follower that receives the states in any order ends up identical.
    f1, f2 = Follower(), Follower()
    states = [PlaybackState(**{**st.__dict__, "version": st.version - 1, "playing": False}), st]
    for s in states:
        f1.accept(s)
    for s in reversed(states):
        f2.accept(s)
    assert f1.state == f2.state == st


def test_stale_pause_position_not_trusted():
    host, clk = started_host()
    v = host.state.version
    host.apply(Intent("seek", base_version=v, position=50.0, user="A"))
    st = host.apply(Intent("pause", base_version=v, position=11.0, user="B"))
    assert st is not None
    assert abs(st.position - 50.0) < 0.01  # B's position was from before the seek


def test_play_is_scheduled_in_the_future():
    host, clk = started_host()
    host.apply(Intent("pause", base_version=host.state.version, user="A"))
    st = host.apply(Intent("play", base_version=host.state.version, user="A"))
    assert st.anchor == clk.t + START_DELAY
    assert st.waiting_for_start(clk.t)
    assert st.position_at(clk.t + START_DELAY + 2) == st.position + 2


def test_intents_ignored_while_clip_loading():
    clk = FakeClock()
    host = HostAuthority(clock=clk)
    host.load_clip("c1", by="A")
    assert host.apply(Intent("play", base_version=host.state.version, user="B")) is None
    st = host.start_clip()
    assert st.playing


def test_speed_change_rebases_position():
    host, clk = started_host()
    before = host.state.position_at(clk.t)
    st = host.apply(Intent("speed", base_version=host.state.version, speed=0.5, user="A"))
    assert abs(st.position - before) < 1e-6
    clk.t += 4
    assert abs(st.position_at(clk.t) - (before + 2.0)) < 1e-6


# --- Follower -------------------------------------------------------------

def test_follower_ignores_old_versions():
    f = Follower()
    assert f.accept(PlaybackState(version=5))
    assert not f.accept(PlaybackState(version=4))
    assert not f.accept(PlaybackState(version=5))


def test_follower_fixes_pause_mismatch():
    f = Follower()
    f.accept(PlaybackState(version=1, playing=False, position=12.0, anchor=0))
    c = f.tick(100.0, PlayerStatus(position=15.0, paused=False, speed=1.0))
    assert c.pause is True and c.seek == 12.0


def test_follower_starts_playing_when_should():
    f = Follower()
    f.accept(PlaybackState(version=1, playing=True, position=0.0, anchor=100.0))
    c = f.tick(99.9, PlayerStatus(position=0.0, paused=True, speed=1.0))
    assert c.pause is None  # still waiting for the scheduled start
    c = f.tick(100.0 + 0.01, PlayerStatus(position=0.0, paused=True, speed=1.0))
    assert c.pause is False


def test_small_drift_is_fixed_with_speed_not_seek():
    f = Follower()
    f.accept(PlaybackState(version=1, playing=True, position=0.0, anchor=0.0))
    c = f.tick(10.0, PlayerStatus(position=10.4, paused=False, speed=1.0))
    assert c.seek is None and c.speed is not None and c.speed < 1.0
    c = f.tick(10.0, PlayerStatus(position=9.6, paused=False, speed=1.0))
    assert c.seek is None and c.speed > 1.0


def test_big_drift_seeks_once():
    f = Follower()
    f.accept(PlaybackState(version=1, playing=True, position=0.0, anchor=0.0))
    c = f.tick(10.0, PlayerStatus(position=14.0, paused=False, speed=1.0))
    assert c.seek == 10.0


def test_no_seek_while_buffering():
    f = Follower()
    f.accept(PlaybackState(version=1, playing=True, position=0.0, anchor=0.0))
    c = f.tick(10.0, PlayerStatus(position=4.0, paused=False, speed=1.0, buffering=True))
    assert c.seek is None


def test_simulated_drift_converges():
    """A player running 2 % fast stays within tolerance thanks to nudging."""
    f = Follower()
    f.accept(PlaybackState(version=1, playing=True, position=0.0, anchor=0.0))
    pos, speed, t, dt = 0.0, 1.0, 0.0, 0.25
    worst = 0.0
    for _ in range(4 * 120):  # two minutes
        c = f.tick(t, PlayerStatus(position=pos, paused=False, speed=speed))
        if c.seek is not None:
            pos = c.seek
        if c.speed is not None:
            speed = c.speed
        t += dt
        pos += dt * speed * 1.02  # this machine's clock runs 2 % fast
        if t > 5:
            worst = max(worst, abs(pos - t))
    assert worst < 0.2


# --- ClockSync ------------------------------------------------------------

def test_clock_sync_prefers_low_rtt_samples():
    cs = ClockSync()
    true_offset = 3.0
    # Good samples: symmetric 40 ms RTT
    for i in range(5):
        t0 = 100.0 + i
        cs.add_sample(t0, t0 + 0.02 + true_offset, t0 + 0.04)
    # Bad samples: reply delayed 800 ms on the way back (busy file channel)
    for i in range(5):
        t0 = 200.0 + i
        cs.add_sample(t0, t0 + 0.02 + true_offset, t0 + 0.84)
    assert abs(cs.offset - true_offset) < 0.005


def test_clock_sync_ignores_few_good_among_many_bad():
    # Busy start: only 2 clean samples, 6 delayed ones with mid-size RTTs.
    # The old "median of the 5 lowest RTTs" picked delayed ones.
    cs = ClockSync()
    true_offset = -1.5
    for i, back in enumerate([0.30, 0.45, 0.02, 0.25, 0.60, 0.02, 0.35, 0.50]):
        t0 = 10.0 + i
        cs.add_sample(t0, t0 + 0.02 + true_offset, t0 + 0.02 + back)
    assert abs(cs.offset - true_offset) < 0.005
    assert cs.rtt < 0.05


# --- ReadyGate ------------------------------------------------------------

MB = 1024 * 1024


def test_full_file_is_always_ready():
    assert can_play_without_stall(PeerProgress(received=10, total=10), None, False)


def test_non_streamable_needs_whole_file():
    pp = PeerProgress(received=90 * MB, total=100 * MB, rate=50 * MB)
    assert not can_play_without_stall(pp, 60.0, streamable=False)


def test_fast_download_starts_after_prebuffer():
    # 100 MB, 100 s → 1 MB/s bitrate; downloading at 3 MB/s
    pp = PeerProgress(received=6 * MB, total=100 * MB, rate=3 * MB)
    assert can_play_without_stall(pp, 100.0, streamable=True)
    pp.received = 2 * MB
    assert not can_play_without_stall(pp, 100.0, streamable=True)


def test_slow_download_waits_until_it_cannot_stall():
    # 100 MB, 100 s → 1 MB/s bitrate; downloading at 0.5 MB/s
    pp = PeerProgress(received=10 * MB, total=100 * MB, rate=0.5 * MB)
    assert not can_play_without_stall(pp, 100.0, streamable=True)  # 180 s left > 100 s
    pp.received = 60 * MB  # 80 s left + 5 s safety <= 100 s
    assert can_play_without_stall(pp, 100.0, streamable=True)


def test_gate_waits_for_everyone_and_skip_works():
    g = ReadyGate("c1", ["A", "B"], duration=100.0, streamable=False, total=100 * MB)
    g.update("A", 100 * MB, 100 * MB, 0, complete=True)
    g.update("B", 10 * MB, 100 * MB, 1 * MB)
    assert not g.all_ready()
    g.skip("B")
    assert g.all_ready()
    snap = g.snapshot()
    assert snap["peers"]["A"]["ready"] is True
