"""Sync core for P2P Watch Together — pure Python, no Qt, no networking.

Design (see plan doc):
- The host is the only authority over playback state. Everyone (including the
  host's own UI) sends *intents*; the host applies them in arrival order and
  publishes a full, versioned ``PlaybackState``.
- All clients share a clock with the host (``ClockSync``), so every client can
  compute where playback is *right now* from the last state alone.
- ``Follower`` turns (state, local player status) into a small correction
  (pause / seek / speed) on every local tick. Small drift is fixed by nudging
  the speed, big drift by one seek, and nothing is seeked while buffering.
- ``ReadyGate`` decides when a new clip may start: only when every participant
  either has the whole file or downloads fast enough to never stall.
"""

from __future__ import annotations

import math
import statistics
import time
from dataclasses import dataclass, field, asdict, replace
from typing import Optional

# How far in the future a "play" is scheduled so every peer starts together.
START_DELAY = 0.35
# Drift thresholds (seconds)
DRIFT_IGNORE = 0.08       # below this: in sync
DRIFT_SETTLED = 0.03      # rate correction stops once drift is below this
DRIFT_HARD = 1.0          # above this: one hard seek
RATE_NUDGE = 0.05         # +/- 5 % speed while correcting
SEEK_EPSILON = 0.05       # paused position tolerance


MAX_POSITION = 24 * 3600.0     # anything beyond is garbage from a peer
MIN_SPEED, MAX_SPEED = 0.1, 4.0


def now() -> float:
    return time.time()


def _num(v, default, lo=None, hi=None):
    """Float from a peer message: finite and within [lo, hi], else default."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(f):
        return default
    if lo is not None and f < lo:
        return default
    if hi is not None and f > hi:
        return default
    return f


# ---------------------------------------------------------------------------
# Clock sync (NTP-style)
# ---------------------------------------------------------------------------

class ClockSync:
    """Estimates ``host_time - local_time`` from ping/pong samples.

    Guest sends ``t0`` (local), host answers with its time ``th``; guest
    receives at ``t1``. offset = th - (t0 + t1) / 2, rtt = t1 - t0.
    The estimate is the median offset of the samples whose RTT is close to
    the lowest one, which filters out samples delayed by a busy file channel.
    """

    def __init__(self, keep: int = 20, best: int = 5):
        self._samples: list[tuple[float, float]] = []  # (rtt, offset)
        self._keep = keep
        self._best = best
        self.offset = 0.0
        self.rtt = 0.0
        self.synced = False

    def add_sample(self, t0: float, th: float, t1: float) -> None:
        rtt = max(0.0, t1 - t0)
        offset = th - (t0 + t1) / 2.0
        self._samples.append((rtt, offset))
        if len(self._samples) > self._keep:
            self._samples.pop(0)
        # Only samples whose round trip is close to the fastest one: a slow
        # round trip is usually delayed on one side only (busy file channel),
        # which skews its offset by up to rtt/2.
        ordered = sorted(self._samples)
        limit = ordered[0][0] * 1.5 + 0.005
        best = [s for s in ordered if s[0] <= limit][: self._best]
        self.offset = statistics.median(o for _, o in best)
        self.rtt = statistics.median(r for r, _ in best)
        self.synced = True

    def host_now(self, local: Optional[float] = None) -> float:
        return (now() if local is None else local) + self.offset


# ---------------------------------------------------------------------------
# Playback state
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PlaybackState:
    version: int = 0
    clip_id: Optional[str] = None
    playing: bool = False
    position: float = 0.0     # position (s) valid at ``anchor``
    speed: float = 1.0
    anchor: float = 0.0       # host time at which ``position`` holds
    by: str = ""              # display name of whoever caused this version
    action: str = ""          # play / pause / seek / speed / load — for status text

    def position_at(self, host_t: float) -> float:
        if not self.playing or host_t <= self.anchor:
            return self.position
        return self.position + (host_t - self.anchor) * self.speed

    def waiting_for_start(self, host_t: float) -> bool:
        """True while a scheduled play has not started yet."""
        return self.playing and host_t < self.anchor

    def to_msg(self) -> dict:
        d = asdict(self)
        d["type"] = "state"
        return d

    @staticmethod
    def from_msg(msg: dict) -> "PlaybackState":
        clip_id = msg.get("clip_id")
        return PlaybackState(
            version=int(_num(msg.get("version"), 0, 0)),
            clip_id=clip_id if isinstance(clip_id, str) else None,
            playing=bool(msg.get("playing", False)),
            position=_num(msg.get("position"), 0.0, 0.0, MAX_POSITION),
            speed=_num(msg.get("speed"), 1.0, MIN_SPEED, MAX_SPEED),
            anchor=_num(msg.get("anchor"), 0.0, 0.0),
            by="".join(c for c in str(msg.get("by", "")) if c.isprintable() and c not in "<>")[:40],
            action=str(msg.get("action", ""))[:10],
        )


@dataclass
class Intent:
    """A participant's wish. Absolute, never a toggle."""
    kind: str                       # play | pause | seek | speed
    base_version: int = 0           # state version the sender was looking at
    position: Optional[float] = None
    speed: Optional[float] = None
    user: str = ""

    def to_msg(self) -> dict:
        d = asdict(self)
        d["type"] = "intent"
        return d

    @staticmethod
    def from_msg(msg: dict, user: str = "") -> "Intent":
        pos = msg.get("position")
        spd = msg.get("speed")
        return Intent(
            kind=str(msg.get("kind", ""))[:10],
            base_version=int(_num(msg.get("base_version"), 0, 0)),
            position=None if pos is None else _num(pos, None, 0.0, MAX_POSITION),
            speed=None if spd is None else _num(spd, None, MIN_SPEED, MAX_SPEED),
            user=user or str(msg.get("user", ""))[:40],
        )


class HostAuthority:
    """Owns the one true ``PlaybackState``. Runs on the host only."""

    def __init__(self, clock=now):
        self._clock = clock
        self.state = PlaybackState(anchor=clock())
        self.gate_open = True   # False while a new clip is still loading

    def _bump(self, **changes) -> PlaybackState:
        self.state = replace(self.state, version=self.state.version + 1, **changes)
        return self.state

    def load_clip(self, clip_id: str, by: str) -> PlaybackState:
        # Note: also used to replace a clip that is still loading (drag & drop).
        """New clip: paused at 0 until the ReadyGate opens."""
        self.gate_open = False
        return self._bump(clip_id=clip_id, playing=False, position=0.0,
                          anchor=self._clock(), by=by, action="load")

    def start_clip(self, by: str = "") -> PlaybackState:
        """ReadyGate opened: everyone starts together."""
        self.gate_open = True
        return self._bump(playing=True, position=0.0,
                          anchor=self._clock() + START_DELAY, by=by, action="play")

    def apply(self, intent: Intent) -> Optional[PlaybackState]:
        """Apply an intent. Returns the new state, or None if nothing changed.

        Concurrency rules:
        - Intents are applied strictly in arrival order (one host = one order).
        - play/pause are idempotent: two people pressing pause → one change.
        - If the sender's view was stale (base_version < current), its
          position is not trusted for play/pause; the host's current position
          is used instead, so nobody jumps back to an old spot.
        - seek always uses the requested position (that's the point of a seek).
        """
        t = self._clock()
        st = self.state
        cur = st.position_at(t)
        stale = intent.base_version < st.version
        kind = intent.kind

        if kind in ("play", "pause", "seek") and not self.gate_open:
            return None  # clip still loading — ReadyGate decides the start

        if kind == "play":
            if st.playing:
                return None
            pos = cur if (stale or intent.position is None) else intent.position
            return self._bump(playing=True, position=max(0.0, pos),
                              anchor=t + START_DELAY, by=intent.user, action="play")

        if kind == "pause":
            if not st.playing:
                return None
            if st.waiting_for_start(t):
                pos = st.position
            elif stale or intent.position is None:
                pos = cur
            else:
                # Trust the sender's position only if it is plausible.
                pos = intent.position if abs(intent.position - cur) < 2.0 else cur
            return self._bump(playing=False, position=max(0.0, pos), anchor=t,
                              by=intent.user, action="pause")

        if kind == "seek":
            if intent.position is None:
                return None
            pos = max(0.0, intent.position)
            # Anchored *now*, not START_DELAY ahead: whoever seeked already
            # jumped locally, and everyone else lands on the right spot
            # because the Follower computes the position at host time.
            return self._bump(position=pos, anchor=t, by=intent.user, action="seek")

        if kind == "speed":
            if intent.speed is None or not MIN_SPEED <= intent.speed <= MAX_SPEED \
                    or intent.speed == st.speed:
                return None
            return self._bump(speed=float(intent.speed), position=cur,
                              anchor=max(t, st.anchor) if st.playing else t,
                              by=intent.user, action="speed")
        return None


# ---------------------------------------------------------------------------
# Follower — keeps the local player on the shared state
# ---------------------------------------------------------------------------

@dataclass
class PlayerStatus:
    position: Optional[float]
    paused: bool
    speed: float
    buffering: bool = False


@dataclass
class Correction:
    pause: Optional[bool] = None     # set pause property to this
    seek: Optional[float] = None     # absolute seek target
    speed: Optional[float] = None    # set speed to this
    note: str = ""                   # for debug / status

    def is_empty(self) -> bool:
        return self.pause is None and self.seek is None and self.speed is None


class Follower:
    """Computes corrections for the local player. Call ``tick`` ~4x per second."""

    def __init__(self):
        self.state: Optional[PlaybackState] = None
        self._correcting = False
        self.last_drift = 0.0
        self._seek_version = -1   # last "seek" state applied exactly

    def accept(self, state: PlaybackState) -> bool:
        """Take a state if it is newer. Returns True if accepted."""
        if self.state is not None and state.version <= self.state.version:
            return False
        self.state = state
        return True

    def tick(self, host_t: float, p: PlayerStatus) -> Correction:
        st = self.state
        c = Correction()
        if st is None or p.position is None:
            return c
        target = st.position_at(host_t)

        if not st.playing or st.waiting_for_start(host_t):
            # Must be paused at ``target`` (play may be scheduled shortly).
            if not p.paused:
                c.pause = True
            # A new paused seek (e.g. a frame step, ~16 ms) is applied exactly,
            # even when it is smaller than the normal tolerance.
            exact = st.action == "seek" and st.version != self._seek_version
            if exact or abs(p.position - target) > SEEK_EPSILON:
                if abs(p.position - target) > 0.001:
                    c.seek = target
                self._seek_version = st.version
            if p.speed != st.speed:
                c.speed = st.speed
            self._correcting = False
            self.last_drift = 0.0
            return c

        # Should be playing.
        if p.paused:
            c.pause = False
            if abs(p.position - target) > SEEK_EPSILON:
                c.seek = target
            c.speed = st.speed
            self._correcting = False
            return c

        drift = p.position - target   # >0: we are ahead
        self.last_drift = drift
        if p.buffering:
            # Never seek while buffering — that just restarts the buffering.
            if p.speed != st.speed:
                c.speed = st.speed
            c.note = "buffering"
            return c

        ad = abs(drift)
        if ad > DRIFT_HARD:
            c.seek = target
            c.speed = st.speed
            c.note = "hard"
            self._correcting = False
            return c
        if ad > DRIFT_IGNORE or (self._correcting and ad > DRIFT_SETTLED):
            self._correcting = True
            factor = (1.0 - RATE_NUDGE) if drift > 0 else (1.0 + RATE_NUDGE)
            want = round(st.speed * factor, 4)
            if p.speed != want:
                c.speed = want
            c.note = "nudge"
            return c
        self._correcting = False
        if p.speed != st.speed:
            c.speed = st.speed
        return c


# ---------------------------------------------------------------------------
# Ready gate — when may a new clip start?
# ---------------------------------------------------------------------------

PREBUFFER_SECONDS = 5.0     # always have at least this much video loaded
SAFETY_SECONDS = 5.0        # download must finish this long before playback catches up
STALL_SECONDS = 10.0        # no progress for this long → "stuck"


@dataclass
class PeerProgress:
    received: int = 0          # contiguous bytes from the start
    total: int = 0
    rate: float = 0.0          # bytes/s, smoothed
    updated: float = field(default_factory=now)
    complete: bool = False

    def to_msg(self) -> dict:
        return {"received": self.received, "total": self.total,
                "rate": self.rate, "complete": self.complete}


def can_play_without_stall(pp: PeerProgress, duration: Optional[float],
                           streamable: bool) -> bool:
    """True if this peer can start now and play through without stalling."""
    if pp.complete or (pp.total > 0 and pp.received >= pp.total):
        return True
    if not streamable or not duration or duration <= 0 or pp.total <= 0:
        return False  # must have the whole file
    bytes_per_sec = pp.total / duration          # average bitrate
    if pp.received < PREBUFFER_SECONDS * bytes_per_sec:
        return False
    if pp.rate <= 0:
        return False
    # Download and playback both advance linearly. If the download is faster
    # than the bitrate, the gap only grows → the prebuffer is enough (with
    # 20 % headroom for rate jitter). If slower, the gap shrinks and the
    # critical moment is the end: download must finish SAFETY before playback.
    if pp.rate >= bytes_per_sec * 1.2:
        return True
    t_dl = (pp.total - pp.received) / pp.rate
    return t_dl + SAFETY_SECONDS <= duration


class ReadyGate:
    """Tracks per-peer loading progress for the current clip (host side)."""

    def __init__(self, clip_id: str, peers: list[str], duration: Optional[float],
                 streamable: bool, total: int):
        self.clip_id = clip_id
        self.duration = duration
        self.streamable = streamable
        self.progress: dict[str, PeerProgress] = {
            p: PeerProgress(total=total) for p in peers}
        self.forced_skip: set[str] = set()
        self.started = False

    def update(self, peer: str, received: int, total: int, rate: float,
               complete: bool = False) -> None:
        pp = self.progress.setdefault(peer, PeerProgress(total=total))
        if received > pp.received or complete:
            pp.updated = now()
        pp.received = received
        pp.total = total or pp.total
        pp.rate = rate
        pp.complete = complete or (pp.total > 0 and received >= pp.total)

    def remove_peer(self, peer: str) -> None:
        self.progress.pop(peer, None)

    def skip(self, peer: str) -> None:
        """Host chose 'start without X'."""
        self.forced_skip.add(peer)

    def peer_ready(self, peer: str) -> bool:
        if peer in self.forced_skip:
            return True
        pp = self.progress.get(peer)
        return pp is not None and can_play_without_stall(pp, self.duration, self.streamable)

    def all_ready(self) -> bool:
        return all(self.peer_ready(p) for p in self.progress)

    def stalled(self) -> list[str]:
        t = now()
        return [p for p, pp in self.progress.items()
                if not self.peer_ready(p) and t - pp.updated > STALL_SECONDS]

    def eta(self, peer: str) -> Optional[float]:
        """Seconds until this peer is ready (rough), None if unknown."""
        pp = self.progress.get(peer)
        if pp is None:
            return None
        if self.peer_ready(peer):
            return 0.0
        if pp.rate <= 0:
            return None
        remaining = pp.total - pp.received
        if self.streamable and self.duration and pp.total > 0:
            bps = pp.total / self.duration
            to_prebuffer = max(0.0, (PREBUFFER_SECONDS * bps - pp.received) / pp.rate)
            if pp.rate >= bps * 1.2:
                return to_prebuffer
            # Ready once remaining/rate + safety <= duration
            return max(to_prebuffer, remaining / pp.rate + SAFETY_SECONDS - self.duration)
        return remaining / pp.rate

    def snapshot(self) -> dict:
        return {
            "type": "progress",
            "clip_id": self.clip_id,
            "peers": {p: {**pp.to_msg(), "ready": self.peer_ready(p),
                          "eta": self.eta(p)}
                      for p, pp in self.progress.items()},
        }
