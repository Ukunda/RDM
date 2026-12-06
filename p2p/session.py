"""P2P Watch Together session — host/guest logic, no Qt.

Topology: star. Every guest has one WebRTC link to the host. The host is the
only authority for playback state and for which clip is current; it also
relays clip files (a guest's clip goes guest → host → other guests, streamed
while it arrives).

Prefetch: while a clip plays, the host reserves the *next* clip (asked from
the next contributor in the rotation) and everyone downloads it in the
background — always after, and never in competition with, the current clip.
The reservation is never binding: a clip shared directly (drag & drop)
always replaces the current one at once, even while that one is loading.

Everything that arrives from a peer is validated: ids, sizes, positions,
and that file data only comes from the peer we asked for it.

Thread model: everything here runs on the ``LoopThread``. Public methods are
safe to call from any thread and return ``concurrent.futures.Future``.
Events are delivered by calling methods on ``SessionEvents`` from the loop
thread; the Qt adapter re-emits them as queued signals.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import struct
import time
import uuid
from typing import Optional

from . import codes
from .clips import (BadMeta, ClipMeta, ClipStore, clean_text, probe_media, quick_clip_id,
                    valid_clip_id)
from .peer import LoopThread, PeerLink, make_config
from .sync_core import (PREBUFFER_SECONDS, ClockSync, HostAuthority, Intent,
                        PlaybackState, ReadyGate)

log = logging.getLogger("rdm.p2p")

CHUNK = 64000
READ_BLOCK = 1024 * 1024
_HDR = struct.Struct("!B16sQ")          # kind, clip id (16 bytes), offset
_KIND_DATA = 1
PROGRESS_INTERVAL = 0.5
STATE_INTERVAL = 1.0
LOAD_COOLDOWN = 2.0                     # ignore a 2nd clip change this soon after one
PROVIDE_TIMEOUT = 15.0                  # contributor must offer a clip within this time
PREPARE_TIMEOUT = 300.0                 # ... or this long once it said it is shrinking one
MAX_PEERS = 8                           # guests per host
READ_RETRIES = 20                       # x 50 ms before a missing file counts as gone
_USER_ID_RE = re.compile(r"^[0-9a-f]{8,16}$")

NOW, PREFETCH = "now", "prefetch"


def _int(v, lo: int = 0, hi: Optional[int] = None) -> Optional[int]:
    """Int from a peer message within [lo, hi], else None."""
    if isinstance(v, bool):
        return None
    try:
        i = int(v)
    except (TypeError, ValueError, OverflowError):
        return None
    if i < lo or (hi is not None and i > hi):
        return None
    return i


class SessionEvents:
    """Override what you need. Called on the loop thread."""

    def on_connected(self): ...
    def on_disconnected(self, reason: str): ...
    def on_users(self, users: list): ...
    def on_state(self, state: PlaybackState): ...
    def on_clip(self, meta: ClipMeta): ...
    def on_next_clip(self, meta: Optional[ClipMeta]): ...   # reserved next clip (or None)
    def on_clip_progress(self, snapshot: dict): ...
    def on_clip_playable(self, clip_id: str, path: str, partial: bool): ...
    def on_notice(self, text: str): ...
    def on_room(self, room: dict, by: str): ...             # room settings changed

    def on_provide_clip(self, prefetch: bool = False):
        """Pick a clip from your library and ``share_clip(path, prefetch=prefetch)``
        it, or ``no_clip(prefetch)``."""


class P2PSession:
    def __init__(self, name: str, cache_dir: str, events: Optional[SessionEvents] = None,
                 stun: Optional[list] = None, turn_url: str = "", turn_user: str = "",
                 turn_pass: str = "", share_clips: bool = False, autoplay: bool = False,
                 guest_clips: bool = True):
        self.name = clean_text(name) or "Gast"
        self.user_id = uuid.uuid4().hex[:8]
        self.events = events or SessionEvents()
        self.is_host = False
        self.connected = False
        self._config = make_config(stun, turn_url, turn_user, turn_pass)
        self._lt = LoopThread()
        self.store = ClipStore(cache_dir)
        self.clock = ClockSync()
        self.state = PlaybackState()
        self.current: Optional[ClipMeta] = None
        self.next_meta: Optional[ClipMeta] = None
        self.users: dict[str, str] = {self.user_id: self.name}
        self.host_id: Optional[str] = None
        # Guest: offer my own library to the round (opt-in). The host's
        # library is always used.
        self.share_clips = bool(share_clips)
        # Room settings, owned by the host (guests get a copy):
        #   autoplay    - next clip starts by itself when one ends
        #   guest_clips - the rotation also asks guests who share their clips
        self.room = {"autoplay": bool(autoplay), "guest_clips": bool(guest_clips)}
        self._sharing: dict[str, bool] = {}           # user id -> shares clips
        # host only
        self.authority: Optional[HostAuthority] = None
        self.gate: Optional[ReadyGate] = None
        self.links: dict[str, PeerLink] = {}          # guest id -> link
        self._invites: dict[str, PeerLink] = {}       # invite id -> link
        self._last_load = 0.0
        self._rotation = 0                            # round-robin over contributors
        self._pending: dict[str, Optional[dict]] = {NOW: None, PREFETCH: None}
        self._promote_on_arrival = False              # Next pressed while next is prepared
        # guest only
        self.host_link: Optional[PeerLink] = None
        # both
        self._serve_tasks: dict[tuple, asyncio.Task] = {}
        self._sources: dict[str, PeerLink] = {}       # clip id -> link we fetch it from
        self._progress_task: Optional[asyncio.Task] = None
        self._bg: list[asyncio.Task] = []
        self._playable_sent: set[str] = set()

    # ===================================================================
    # Public API (any thread)
    # ===================================================================
    def host_now(self) -> float:
        return time.time() if self.is_host else self.clock.host_now()

    def start_host(self):
        return self._lt.submit(self._start_host())

    def create_invite(self):
        """Host: returns a Future with an offer code for one new guest."""
        return self._lt.submit(self._create_invite())

    def accept_answer(self, code: str):
        """Host: finish connecting the guest that sent this answer code."""
        return self._lt.submit(self._accept_answer(code))

    def join(self, offer_code: str):
        """Guest: returns a Future with the answer code to send back."""
        return self._lt.submit(self._join(offer_code))

    def intent(self, kind: str, position: Optional[float] = None,
               speed: Optional[float] = None):
        return self._lt.submit(self._intent(kind, position, speed))

    def share_clip(self, path: str, name: Optional[str] = None, prefetch: bool = False):
        """Share a local file.

        ``prefetch=False``: it becomes the current clip for everyone right
        away (drag & drop, or answering a "now" request).
        ``prefetch=True``: it is offered as the reserved next clip.
        ``name`` is the display name (e.g. the original's name when ``path``
        is a watch copy).
        """
        return self._lt.submit(self._share_clip(path, name, prefetch))

    def preparing(self, prefetch: bool = False):
        """Tell the host a requested clip is being prepared, so it waits longer."""
        return self._lt.submit(self._preparing(prefetch))

    def request_next(self):
        """Next clip (anyone may ask): the reserved one, else from the rotation."""
        return self._lt.submit(self._request_next())

    def no_clip(self, prefetch: bool = False):
        """Answer to on_provide_clip: I have nothing left to share."""
        return self._lt.submit(self._no_clip(prefetch))

    def start_without(self, user_id: str):
        """Host: stop waiting for this user."""
        return self._lt.submit(self._start_without(user_id))

    def set_autoplay(self, on: bool):
        """Anyone: switch autoplay for the whole round."""
        return self._lt.submit(self._set_room({"autoplay": bool(on)}))

    def set_guest_clips(self, on: bool):
        """Host: also take clips from guests who share theirs, or only mine."""
        return self._lt.submit(self._set_room({"guest_clips": bool(on)}))

    def set_share_clips(self, on: bool):
        """Guest: offer my library to the round (or stop)."""
        return self._lt.submit(self._set_share(bool(on)))

    def close(self):
        fut = self._lt.submit(self._close())
        try:
            fut.result(5)
        except Exception:  # noqa: BLE001
            pass
        self._lt.stop()

    # ===================================================================
    # Host side
    # ===================================================================
    async def _start_host(self):
        self.is_host = True
        self.host_id = self.user_id
        self.authority = HostAuthority()
        self.state = self.authority.state
        self.connected = True
        self._bg.append(asyncio.ensure_future(self._host_state_loop()))
        self.events.on_users(self._user_list())
        self.events.on_connected()

    async def _create_invite(self) -> str:
        if len(self.links) + len(self._invites) >= MAX_PEERS:
            raise codes.CodeError(f"Mehr als {MAX_PEERS} Gäste gehen nicht.")
        invite = uuid.uuid4().hex[:6]
        link = self._new_link()
        link.invite_id = invite
        self._invites[invite] = link
        return await link.make_offer(i=invite, n=self.name)

    async def _accept_answer(self, code: str):
        data = codes.decode(code)
        if data["k"] != "answer":
            raise codes.CodeError("Das ist ein Einladungscode. Hier gehört der Antwort-Code des Gastes hin.")
        link = self._invites.get(data.get("i", ""))
        if link is None:
            raise codes.CodeError("Dieser Antwort-Code passt zu keiner offenen Einladung.")
        await link.accept_answer(data)
        await asyncio.wait_for(link.opened.wait(), 30)
        self._invites.pop(link.invite_id, None)
        # Guest introduces itself with "hello" right after the channel opens.

    async def _host_state_loop(self):
        while True:
            await asyncio.sleep(STATE_INTERVAL)
            self._broadcast(self.authority.state.to_msg())

    def _host_publish(self, st: Optional[PlaybackState]):
        if st is None:
            return
        self.state = st
        self._broadcast(st.to_msg())
        self.events.on_state(st)

    def _host_notice(self, text: str, to: Optional[PeerLink] = None, **extra):
        if to is None:
            self._broadcast({"type": "notice", "text": text, **extra})
            self.events.on_notice(text)
        else:
            to.send({"type": "notice", "text": text, **extra})

    # -- current clip ----------------------------------------------------
    def _host_load_clip(self, meta: ClipMeta, sender: Optional[PeerLink],
                        force: bool = False) -> bool:
        """Make ``meta`` the current clip. Replaces a clip that is still loading."""
        t = time.time()
        if self.current is not None and meta.clip_id == self.current.clip_id:
            return False
        if not force and t - self._last_load < LOAD_COOLDOWN:
            text = "Gerade wurde schon ein Clip gestartet. Bitte kurz warten."
            if sender is None:
                self.events.on_notice(text)
            else:
                self._host_notice(text, to=sender, rejected=meta.clip_id)
            return False
        self._last_load = t
        self._host_cancel(NOW)
        self._promote_on_arrival = False
        if self.next_meta is not None and self.next_meta.clip_id == meta.clip_id:
            self._host_set_next(None)
        self.current = meta
        peers = list(self.users.keys())
        self.gate = ReadyGate(meta.clip_id, peers, meta.duration, meta.streamable, meta.size)
        st = self.authority.load_clip(meta.clip_id, by=meta.owner_name)
        self._broadcast({"type": "clip", "meta": meta.to_msg()})
        self._host_publish(st)
        self.events.on_clip(meta)
        self._local_new_clip(meta)
        return True

    async def _host_gate_tick(self):
        """Called from the progress loop on the host."""
        g = self.gate
        if g is None or g.started:
            return
        cf = self.store.get(g.clip_id)
        if cf is not None:
            g.update(self.user_id, cf.received, cf.meta.size, cf.rate, cf.complete)
        snap = g.snapshot()
        snap["names"] = dict(self.users)
        snap["stalled"] = g.stalled()
        self._broadcast(snap)
        self.events.on_clip_progress(snap)
        if g.all_ready():
            g.started = True
            self._host_publish(self.authority.start_clip(by=""))
            self._host_want_prefetch()

    # -- asking contributors (round-robin) -------------------------------
    def _host_ask(self, kind: str):
        """Ask the next contributor in the rotation for a clip."""
        p = self._pending[kind]
        if p is None:
            p = self._pending[kind] = {"tried": set(), "asked": None, "task": None}
        order = sorted(self._contributors())       # stable order for rotation
        uid = None
        for _ in range(len(order)):
            cand = order[self._rotation % len(order)]
            self._rotation += 1
            if cand not in p["tried"]:
                uid = cand
                break
        if uid is None:
            self._host_cancel(kind)
            if kind == NOW:
                self._host_notice("Niemand hat noch neue Clips. Mischt eure Listen neu.")
            elif self._promote_on_arrival:
                # Next was pressed while the next clip was being prepared, and
                # nobody delivered one: ask for a clip right now instead.
                self._promote_on_arrival = False
                self._host_ask(NOW)
            return
        p["tried"].add(uid)
        if uid != self.user_id and uid not in self.links:
            self._host_ask(kind)                  # left a moment ago: skip them
            return
        p["asked"] = uid
        if p["task"] is not None:
            p["task"].cancel()
        p["task"] = asyncio.ensure_future(self._provide_timeout(kind, uid))
        if uid == self.user_id:
            self.events.on_provide_clip(kind == PREFETCH)
        else:
            self.links[uid].send({"type": "provide_clip", "prefetch": kind == PREFETCH})

    def _contributors(self) -> list:
        """Whose libraries the rotation uses: the host's, plus guests who
        share theirs (if the host allows guest clips)."""
        out = [self.user_id]
        if self.room["guest_clips"]:
            out += [uid for uid in self.links if self._sharing.get(uid)]
        return out

    def _host_reask_if_excluded(self):
        """Someone asked for a clip is no longer a contributor: ask the next one."""
        allowed = set(self._contributors())
        for kind in (NOW, PREFETCH):
            p = self._pending[kind]
            if p is not None and p["asked"] is not None and p["asked"] not in allowed:
                self._host_ask(kind)

    def _room_msg(self, by: str) -> dict:
        return {"type": "room", "by": by, **self.room}

    def _host_set_room(self, changes: dict, by: str, from_guest: bool = False):
        new = dict(self.room)
        if isinstance(changes.get("autoplay"), bool):
            new["autoplay"] = changes["autoplay"]
        if isinstance(changes.get("guest_clips"), bool) and not from_guest:
            new["guest_clips"] = changes["guest_clips"]   # only the host decides this
        if new == self.room:
            return
        self.room = new
        self._broadcast(self._room_msg(by))
        self.events.on_room(dict(new), by)
        self._broadcast({"type": "users", "users": self._user_list()})
        self.events.on_users(self._user_list())
        self._host_reask_if_excluded()

    def _host_set_sharing(self, uid: str, on: bool):
        if self._sharing.get(uid, False) == on:
            return
        self._sharing[uid] = on
        name = self.users.get(uid, "Jemand")
        self.events.on_notice(f"{name} teilt {'jetzt' if on else 'nicht mehr'} eigene Clips")
        self._broadcast({"type": "users", "users": self._user_list()})
        self.events.on_users(self._user_list())
        self._host_reask_if_excluded()

    async def _provide_timeout(self, kind: str, uid: str, delay: float = PROVIDE_TIMEOUT):
        await asyncio.sleep(delay)
        p = self._pending[kind]
        if p is not None and p["asked"] == uid:
            self._host_ask(kind)

    def _host_cancel(self, kind: str):
        p = self._pending[kind]
        if p is not None and p["task"] is not None:
            p["task"].cancel()
        self._pending[kind] = None

    def _host_preparing(self, uid: str, prefetch: bool):
        """The asked contributor is shrinking its clip: wait longer for it."""
        kind = PREFETCH if prefetch else NOW
        p = self._pending[kind]
        if p is None or p["asked"] != uid:
            return
        if p["task"] is not None:
            p["task"].cancel()
        p["task"] = asyncio.ensure_future(self._provide_timeout(kind, uid, PREPARE_TIMEOUT))
        if kind == NOW or self._promote_on_arrival:
            self._host_notice(f"{self.users.get(uid, 'Jemand')} bereitet den nächsten Clip vor …")

    def _host_no_clip(self, uid: str, prefetch: bool):
        kind = PREFETCH if prefetch else NOW
        p = self._pending[kind]
        if p is not None and p["asked"] == uid:
            self._host_ask(kind)

    def _host_next_request(self, force: bool = False):
        if not force and time.time() - self._last_load < LOAD_COOLDOWN:
            return
        if self.next_meta is not None:
            self._host_load_clip(self.next_meta, None, force=True)
            return
        p = self._pending[PREFETCH]
        if p is not None and p["asked"] is not None:
            # The next clip is being prepared right now: start it when it arrives.
            self._promote_on_arrival = True
            self._host_notice("Der nächste Clip wird noch vorbereitet …")
            return
        if self._pending[NOW] is None:
            self._host_ask(NOW)

    # -- the reserved next clip ------------------------------------------
    def _host_want_prefetch(self):
        if self.next_meta is None and self._pending[PREFETCH] is None \
                and self.gate is not None and self.gate.started:
            self._host_ask(PREFETCH)

    def _host_set_next(self, meta: Optional[ClipMeta]):
        self.next_meta = meta
        if meta is not None and meta.owner != self.user_id and self.store.has_room_for(meta):
            # Have an entry right away, so guests asking early get it streamed
            # as soon as it arrives here.
            self.store.ensure_incoming(meta)
        self._broadcast({"type": "next_clip", "meta": meta.to_msg() if meta else None})
        self.events.on_next_clip(meta)
        self._prune_serves()
        self._maybe_fetch_next()

    def _host_offer(self, meta: ClipMeta, sender: Optional[PeerLink], prefetch: bool):
        """A clip was offered (by a guest, or by the host's own UI)."""
        owner = sender.peer_id if sender is not None else self.user_id
        if not prefetch:
            # An answer to our own request is never "too soon"; the cooldown
            # only throttles unrequested clips (drag & drop).
            p = self._pending[NOW]
            asked = p is not None and p["asked"] == owner
            self._host_load_clip(meta, sender, force=asked)
            return
        p = self._pending[PREFETCH]
        if p is None or p["asked"] != owner:
            return                                # nobody asked this peer (stale/unsolicited)
        self._host_cancel(PREFETCH)
        if self.current is not None and meta.clip_id == self.current.clip_id:
            return                                # same as what plays now
        if self._promote_on_arrival:
            self._promote_on_arrival = False
            self._host_load_clip(meta, sender, force=True)
            return
        self._host_set_next(meta)

    def _host_clip_gone(self, clip_id: str, reporter: str):
        """The owner can't read its file anymore (deleted, moved, blocked)."""
        for meta, is_next in ((self.next_meta, True), (self.current, False)):
            if meta is None or meta.clip_id != clip_id or meta.owner != reporter:
                continue
            cf = self.store.get(clip_id)
            if cf is not None and cf.complete:
                continue                          # host has all of it: serves from its copy
            if is_next:
                self._host_set_next(None)
                self._host_want_prefetch()
            else:
                self._host_notice(f"„{meta.name}“ ist beim Besitzer nicht mehr da — weiter.")
                self._host_next_request(force=True)

    async def _start_without(self, user_id: str):
        if self.gate is not None:
            self.gate.skip(user_id)

    # ===================================================================
    # Guest side
    # ===================================================================
    async def _join(self, offer_code: str) -> str:
        data = codes.decode(offer_code)
        if data["k"] != "offer":
            raise codes.CodeError("Das ist ein Antwort-Code. Hier gehört der Einladungscode des Hosts hin.")
        link = self._new_link()
        self.host_link = link
        answer = await link.accept_offer(data, i=data.get("i", ""), n=self.name)
        self._bg.append(asyncio.ensure_future(self._guest_after_open(link)))
        return answer

    async def _guest_after_open(self, link: PeerLink):
        try:
            await asyncio.wait_for(link.opened.wait(), 120)
        except asyncio.TimeoutError:
            self.events.on_disconnected(
                "Keine Verbindung zustande gekommen. Prüft, ob der Antwort-Code beim Host "
                "angekommen ist. Hinter strengen Routern (CGNAT/DS-Lite) braucht es einen TURN-Server.")
            return
        link.send({"type": "hello", "user_id": self.user_id, "name": self.name,
                   "share": self.share_clips})
        self._bg.append(asyncio.ensure_future(self._guest_ping_loop(link)))

    async def _guest_ping_loop(self, link: PeerLink):
        n = 0
        while link.is_open:
            link.send({"type": "ping", "t0": time.time()})
            n += 1
            await asyncio.sleep(0.5 if n < 8 else 5.0)

    # ===================================================================
    # Both
    # ===================================================================
    def _new_link(self) -> PeerLink:
        return PeerLink(self._config, self._on_message, self._on_binary, self._on_closed)

    def _user_list(self) -> list:
        return [{"id": uid, "name": n, "host": uid == self.host_id,
                 "share": uid == self.host_id or bool(self._sharing.get(uid))}
                for uid, n in self.users.items()]

    def _broadcast(self, msg: dict, exclude: Optional[str] = None):
        for uid, link in list(self.links.items()):
            if uid != exclude:
                link.send(msg)

    async def _intent(self, kind, position, speed):
        it = Intent(kind=kind, base_version=self.state.version, position=position,
                    speed=speed, user=self.name)
        if self.is_host:
            self._host_publish(self.authority.apply(it))
        elif self.host_link is not None:
            self.host_link.send(it.to_msg())

    async def _set_room(self, changes: dict):
        if self.is_host:
            self._host_set_room(changes, by=self.name)
        elif self.host_link is not None:
            self.host_link.send({"type": "set_room", **changes})

    async def _set_share(self, on: bool):
        self.share_clips = on
        if self.is_host:
            return                                # the host's clips are always in
        if self.host_link is not None and self.connected:
            self.host_link.send({"type": "share", "on": on})

    async def _request_next(self):
        if self.is_host:
            self._host_next_request()
        elif self.host_link is not None:
            self.host_link.send({"type": "next"})

    async def _no_clip(self, prefetch: bool):
        if self.is_host:
            self._host_no_clip(self.user_id, prefetch)
        elif self.host_link is not None:
            self.host_link.send({"type": "no_clip", "prefetch": prefetch})

    async def _preparing(self, prefetch: bool):
        if self.is_host:
            self._host_preparing(self.user_id, prefetch)
        elif self.host_link is not None:
            self.host_link.send({"type": "preparing", "prefetch": prefetch})

    async def _share_clip(self, path: str, name: Optional[str], prefetch: bool) -> ClipMeta:
        loop = asyncio.get_running_loop()
        clip_id = await loop.run_in_executor(None, quick_clip_id, path)
        streamable, duration = await loop.run_in_executor(None, probe_media, path)
        meta = ClipMeta(clip_id=clip_id, name=name or os.path.basename(path),
                        size=os.path.getsize(path), owner=self.user_id,
                        owner_name=self.name, streamable=streamable, duration=duration)
        self.store.add_local(meta, path)
        if self.is_host:
            self._host_offer(meta, None, prefetch)
        elif self.host_link is not None:
            self.host_link.send({"type": "clip_offer", "meta": meta.to_msg(),
                                 "prefetch": prefetch})
        return meta

    def _source_for(self, meta: ClipMeta) -> Optional[PeerLink]:
        if meta.owner == self.user_id:
            return None
        return self.links.get(meta.owner) if self.is_host else self.host_link

    def _fetch(self, meta: ClipMeta) -> None:
        """Request the missing part of a clip from whoever has it."""
        cf = self.store.get(meta.clip_id)
        if cf is not None and cf.complete:
            return
        src = self._source_for(meta)
        if src is None:
            return
        if not self.store.has_room_for(meta):
            self.events.on_notice(f"Nicht genug Speicherplatz für „{meta.name}“.")
            return
        cf = cf or self.store.ensure_incoming(meta)
        self._sources[meta.clip_id] = src
        src.send({"type": "file_request", "clip_id": meta.clip_id, "offset": cf.received})

    def _local_new_clip(self, meta: ClipMeta):
        """A clip became current: fetch it if needed, report progress."""
        self.current = meta
        self._prune_serves()
        self._fetch(meta)
        self.store.prune(self._keep_ids())
        if self._progress_task is not None:
            self._progress_task.cancel()
        self._progress_task = asyncio.ensure_future(self._progress_loop(meta.clip_id))

    def _maybe_fetch_next(self):
        """Download the reserved next clip — only once the current one is here."""
        nm = self.next_meta
        if nm is None:
            return
        if self.current is not None and nm.clip_id != self.current.clip_id:
            cur = self.store.get(self.current.clip_id)
            if cur is None or not cur.complete:
                return
        self._fetch(nm)

    def _keep_ids(self) -> set:
        return {m.clip_id for m in (self.current, self.next_meta) if m is not None}

    def _prune_serves(self):
        """Stop sending clips that are neither current nor next anymore."""
        keep = self._keep_ids()
        for key in [k for k in self._serve_tasks if k[1] not in keep]:
            self._serve_tasks.pop(key).cancel()

    async def _progress_loop(self, clip_id: str):
        while True:
            cf = self.store.get(clip_id)
            if cf is not None:
                self._check_playable(cf)
                if self.is_host:
                    await self._host_gate_tick()
                    if self.gate is not None and self.gate.started and cf.complete:
                        self._maybe_fetch_next()
                        return
                elif self.host_link is not None:
                    self.host_link.send({"type": "progress", "clip_id": clip_id,
                                         "received": cf.received, "total": cf.meta.size,
                                         "rate": cf.rate, "complete": cf.complete})
                    if cf.complete:
                        self._maybe_fetch_next()
                        return
            await asyncio.sleep(PROGRESS_INTERVAL)

    def _check_playable(self, cf):
        cid = cf.meta.clip_id
        if cid in self._playable_sent:
            return
        m = cf.meta
        enough = cf.complete
        if not enough and m.streamable and m.duration:
            enough = cf.received >= PREBUFFER_SECONDS * (m.size / m.duration)
        if enough:
            self._playable_sent.add(cid)
            self.events.on_clip_playable(cid, cf.path, not cf.complete)

    def _serving_current(self, link: PeerLink) -> bool:
        if self.current is None:
            return False
        task = self._serve_tasks.get((id(link), self.current.clip_id))
        return task is not None and not task.done()

    async def _serve(self, link: PeerLink, clip_id: str, offset: int):
        cf = self.store.get(clip_id)
        if cf is None:
            return
        cid = bytes.fromhex(clip_id)
        size = cf.meta.size
        loop = asyncio.get_running_loop()
        fails = 0
        try:
            while offset < size and link.is_open:
                # Background transfer (the next clip): the current clip goes first.
                while (self.current is None or clip_id != self.current.clip_id) \
                        and self._serving_current(link):
                    await asyncio.sleep(0.25)
                avail = await self.store.wait_for(clip_id, offset)
                end = min(avail, offset + READ_BLOCK, size)
                try:
                    block = await loop.run_in_executor(None, _read_range, cf.path, offset, end - offset)
                    fails = 0
                except OSError:
                    # .part was just renamed to its final name → retry with the new
                    # path. If it stays unreadable, our file is gone.
                    fails += 1
                    if fails > READ_RETRIES:
                        await self._clip_gone(clip_id)
                        return
                    await asyncio.sleep(0.05)
                    continue
                if not block:
                    await asyncio.sleep(0.1)
                    continue
                for i in range(0, len(block), CHUNK):
                    piece = block[i:i + CHUNK]
                    if not await link.send_binary(_HDR.pack(_KIND_DATA, cid, offset + i) + piece):
                        return
                offset += len(block)
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            log.exception("serving %s failed", clip_id)

    async def _clip_gone(self, clip_id: str):
        cf = self.store.get(clip_id)
        if cf is None or cf.meta.owner != self.user_id:
            return                                # only the owner reports its own file
        log.warning("clip %s is gone from disk", clip_id)
        self.store.forget(clip_id)
        if self.is_host:
            self._host_clip_gone(clip_id, self.user_id)
        elif self.host_link is not None:
            self.host_link.send({"type": "clip_gone", "clip_id": clip_id})

    # -- incoming -------------------------------------------------------
    async def _on_message(self, link: PeerLink, m: dict):
        t = m.get("type")
        try:
            if self.is_host:
                await self._host_message(link, t, m)
            elif link is self.host_link:
                await self._guest_message(link, t, m)
        except BadMeta as e:
            log.warning("bad clip metadata in %s: %s", t, e)
        except Exception:  # noqa: BLE001
            log.exception("error handling %s", t)

    async def _host_message(self, link: PeerLink, t: str, m: dict):
        if t == "hello":
            if link.peer_id is not None:
                return                            # only one hello per link
            uid = str(m.get("user_id", ""))
            if not _USER_ID_RE.match(uid) or uid in self.users:
                uid = uuid.uuid4().hex[:8]        # never take over someone else's id
            link.peer_id, link.peer_name = uid, clean_text(m.get("name", "")) or "Gast"
            self.links[uid] = link
            self.users[uid] = link.peer_name
            self._sharing[uid] = m.get("share") is True
            link.send({"type": "welcome", "host_id": self.user_id, "you": uid,
                       "users": self._user_list(),
                       "room": self._room_msg(""),
                       "state": self.authority.state.to_msg(),
                       "clip": self.current.to_msg() if self.current else None,
                       "next": self.next_meta.to_msg() if self.next_meta else None})
            self._broadcast({"type": "users", "users": self._user_list()})
            self.events.on_users(self._user_list())
            self.events.on_notice(f"{link.peer_name} ist beigetreten")
            return
        uid = link.peer_id
        if uid is None or self.links.get(uid) is not link:
            return
        if t == "ping":
            t0 = m.get("t0")
            if isinstance(t0, (int, float)):
                link.send({"type": "pong", "t0": t0, "th": time.time()})
        elif t == "intent":
            self._host_publish(self.authority.apply(Intent.from_msg(m, user=link.peer_name)))
        elif t == "clip_offer":
            meta = ClipMeta.from_msg(m.get("meta"))
            meta.owner, meta.owner_name = uid, link.peer_name
            self._host_offer(meta, link, bool(m.get("prefetch")))
        elif t == "next":
            self._host_next_request()
        elif t == "set_room":
            self._host_set_room(m, by=link.peer_name, from_guest=True)
        elif t == "share":
            if isinstance(m.get("on"), bool):
                self._host_set_sharing(uid, m["on"])
        elif t == "no_clip":
            self._host_no_clip(uid, bool(m.get("prefetch")))
        elif t == "preparing":
            self._host_preparing(uid, bool(m.get("prefetch")))
        elif t == "file_request":
            self._handle_file_request(link, m)
        elif t == "clip_gone":
            cid = m.get("clip_id")
            if valid_clip_id(cid):
                self._host_clip_gone(cid, uid)
        elif t == "progress":
            g = self.gate
            if g is not None and m.get("clip_id") == g.clip_id:
                size = self.current.size if self.current else 0
                received = _int(m.get("received"), 0, size)
                rate = m.get("rate")
                if received is None or isinstance(rate, bool) \
                        or not isinstance(rate, (int, float)) or not 0 <= rate < 1e10:
                    return
                g.update(uid, received, size, float(rate),
                         bool(m.get("complete")) and received >= size)

    async def _guest_message(self, link: PeerLink, t: str, m: dict):
        if t == "welcome":
            self.host_id = str(m.get("host_id", ""))[:16]
            you = str(m.get("you", ""))
            if _USER_ID_RE.match(you):
                self.user_id = you                # host may have assigned a new id
            self._set_users(m.get("users"))
            self._guest_room(m.get("room"))
            self.connected = True
            self.events.on_connected()
            self._guest_state(PlaybackState.from_msg(m.get("state") or {}))
            if m.get("clip"):
                meta = ClipMeta.from_msg(m["clip"])
                self.events.on_clip(meta)
                self._local_new_clip(meta)
            if m.get("next"):
                self._guest_set_next(ClipMeta.from_msg(m["next"]))
        elif t == "users":
            self._set_users(m.get("users"))
        elif t == "room":
            self._guest_room(m)
        elif t == "state":
            self._guest_state(PlaybackState.from_msg(m))
        elif t == "pong":
            t0, th = m.get("t0"), m.get("th")
            if isinstance(t0, (int, float)) and isinstance(th, (int, float)):
                self.clock.add_sample(float(t0), float(th), time.time())
        elif t == "clip":
            meta = ClipMeta.from_msg(m.get("meta"))
            self.events.on_clip(meta)
            self._local_new_clip(meta)
        elif t == "next_clip":
            self._guest_set_next(ClipMeta.from_msg(m["meta"]) if m.get("meta") else None)
        elif t == "progress":
            self.events.on_clip_progress(m)
        elif t == "file_request":
            self._handle_file_request(link, m)
        elif t == "notice":
            self.events.on_notice(str(m.get("text", ""))[:300])
        elif t == "provide_clip":
            self.events.on_provide_clip(bool(m.get("prefetch")))

    def _set_users(self, users):
        if not isinstance(users, list):
            return
        users = [u for u in users[:MAX_PEERS + 1] if isinstance(u, dict)]
        self.users = {str(u.get("id", ""))[:16]: clean_text(u.get("name", "")) for u in users}
        self._sharing = {str(u.get("id", ""))[:16]: u.get("share") is True for u in users}
        self.events.on_users(self._user_list())

    def _guest_room(self, m):
        if not isinstance(m, dict):
            return
        self.room = {"autoplay": m.get("autoplay") is True,
                     "guest_clips": m.get("guest_clips") is True}
        self.events.on_room(dict(self.room), clean_text(m.get("by", "")))

    def _guest_set_next(self, meta: Optional[ClipMeta]):
        self.next_meta = meta
        self.events.on_next_clip(meta)
        self._prune_serves()
        self._maybe_fetch_next()

    def _guest_state(self, st: PlaybackState):
        if st.version > self.state.version or self.state.version == 0:
            self.state = st
            self.events.on_state(st)

    def _handle_file_request(self, link: PeerLink, m: dict):
        """Serve only the current or the next clip, and only what we have."""
        clip_id = m.get("clip_id")
        offset = _int(m.get("offset"), 0)
        if not valid_clip_id(clip_id) or offset is None or clip_id not in self._keep_ids():
            return
        cf = self.store.get(clip_id)
        if cf is None or offset >= cf.meta.size or link is self._sources.get(clip_id):
            return                                # (never send a clip back to its source)
        self._start_serve(link, clip_id, offset)

    def _start_serve(self, link: PeerLink, clip_id: str, offset: int):
        key = (id(link), clip_id)
        old = self._serve_tasks.pop(key, None)
        if old is not None:
            old.cancel()
        self._serve_tasks[key] = asyncio.ensure_future(self._serve(link, clip_id, offset))

    async def _on_binary(self, link: PeerLink, data: bytes):
        if len(data) < _HDR.size:
            return
        kind, cid, offset = _HDR.unpack_from(data)
        if kind != _KIND_DATA:
            return
        clip_id = cid.hex()
        if self._sources.get(clip_id) is not link:
            return                                # data we didn't ask this peer for
        await self.store.write_chunk(clip_id, offset, data[_HDR.size:])

    async def _on_closed(self, link: PeerLink, reason: str):
        for key in [k for k in self._serve_tasks if k[0] == id(link)]:
            self._serve_tasks.pop(key).cancel()
        for cid in [c for c, l in self._sources.items() if l is link]:
            del self._sources[cid]
        if self.is_host:
            uid = link.peer_id
            if uid and self.links.get(uid) is link:
                del self.links[uid]
                self._sharing.pop(uid, None)
                name = self.users.pop(uid, "Gast")
                if self.gate is not None:
                    self.gate.remove_peer(uid)
                for kind in (NOW, PREFETCH):
                    p = self._pending[kind]
                    if p is not None and p["asked"] == uid:
                        self._host_ask(kind)
                self._broadcast({"type": "users", "users": self._user_list()})
                self.events.on_users(self._user_list())
                self.events.on_notice(f"{name} hat die Runde verlassen")
                # Their clips: the host's copy survives only if it is complete.
                for meta, is_next in ((self.next_meta, True), (self.current, False)):
                    if meta is None or meta.owner != uid:
                        continue
                    cf = self.store.get(meta.clip_id)
                    if cf is not None and cf.complete:
                        continue
                    if is_next:
                        self._host_set_next(None)
                        self._host_want_prefetch()
                    elif self.gate is not None and not self.gate.started:
                        self._host_notice(f"„{meta.name}“ war noch nicht ganz da — weiter.")
                        self._host_next_request(force=True)
            else:
                for inv, l in list(self._invites.items()):
                    if l is link:
                        del self._invites[inv]
        elif link is self.host_link:
            self.connected = False
            self.events.on_disconnected(f"Verbindung zum Host verloren ({reason})")

    async def _close(self):
        for kind in (NOW, PREFETCH):
            self._host_cancel(kind)
        for task in list(self._serve_tasks.values()) + self._bg:
            task.cancel()
        if self._progress_task:
            self._progress_task.cancel()
        links = list(self.links.values()) + list(self._invites.values())
        if self.host_link:
            links.append(self.host_link)
        for link in links:
            await link.close()
        self.store.close()


def _read_range(path: str, offset: int, length: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(offset)
        return f.read(length)
