"""WebRTC peer links (aiortc) and the asyncio loop thread they run on."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Awaitable, Callable, Optional

from aiortc import (RTCConfiguration, RTCIceServer, RTCPeerConnection,
                    RTCSessionDescription)

from . import codes

log = logging.getLogger("rdm.p2p")

DEFAULT_STUN = ["stun:stun.l.google.com:19302", "stun:stun1.l.google.com:19302"]

FILE_HIGH_WATER = 1024 * 1024      # pause sending above this many buffered bytes
FILE_LOW_WATER = 256 * 1024
MAX_CONTROL_MSG = 64 * 1024        # bytes; real messages are < 2 KB
MAX_MSGS_PER_SEC = 100             # control messages per peer before dropping


class LoopThread:
    """Runs one asyncio event loop in a daemon thread."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="p2p-loop", daemon=True)
        self._thread.start()

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def submit(self, coro: Awaitable):
        """Schedule a coroutine from any thread. Returns concurrent Future."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def call(self, fn: Callable, *args):
        self.loop.call_soon_threadsafe(fn, *args)

    def stop(self):
        self.loop.call_soon_threadsafe(self.loop.stop)


def make_config(stun: Optional[list[str]] = None, turn_url: str = "",
                turn_user: str = "", turn_pass: str = "") -> RTCConfiguration:
    servers = [RTCIceServer(urls=u) for u in (DEFAULT_STUN if stun is None else stun)]
    if turn_url:
        servers.append(RTCIceServer(urls=turn_url, username=turn_user, credential=turn_pass))
    return RTCConfiguration(iceServers=servers)


class PeerLink:
    """One WebRTC connection with a ``control`` (JSON) and a ``file`` (binary) channel.

    Both channels are pre-negotiated (fixed ids), so host and guest create
    them identically and no extra signaling round is needed.
    """

    def __init__(self, config: RTCConfiguration,
                 on_message: Callable[["PeerLink", dict], Awaitable[None]],
                 on_binary: Callable[["PeerLink", bytes], Awaitable[None]],
                 on_closed: Callable[["PeerLink", str], Awaitable[None]]):
        self.pc = RTCPeerConnection(configuration=config)
        self.peer_id: Optional[str] = None     # set after hello
        self.peer_name: str = ""
        self.invite_id: Optional[str] = None
        self._on_message = on_message
        self._on_binary = on_binary
        self._on_closed = on_closed
        self.opened = asyncio.Event()
        self._closed = False
        self._low = asyncio.Event()
        self._rate_window = 0.0
        self._rate_count = 0

        self.control = self.pc.createDataChannel("control", negotiated=True, id=0, ordered=True)
        self.file = self.pc.createDataChannel("file", negotiated=True, id=1, ordered=True)
        self.file.bufferedAmountLowThreshold = FILE_LOW_WATER

        @self.control.on("open")
        def _open():
            self.opened.set()

        @self.control.on("message")
        def _msg(m):
            if not isinstance(m, str) or len(m) > MAX_CONTROL_MSG or self._flooding():
                return
            try:
                data = json.loads(m)
            except ValueError:
                return
            if isinstance(data, dict):
                asyncio.ensure_future(self._on_message(self, data))

        @self.file.on("message")
        def _bin(m):
            if isinstance(m, (bytes, bytearray)):
                asyncio.ensure_future(self._on_binary(self, bytes(m)))

        @self.file.on("bufferedamountlow")
        def _low():
            self._low.set()

        @self.pc.on("connectionstatechange")
        async def _state():
            st = self.pc.connectionState
            log.debug("peer %s state %s", self.peer_name or "?", st)
            if st in ("failed", "closed"):
                await self._closed_once("Verbindung getrennt" if st == "closed"
                                        else "Verbindung fehlgeschlagen")

    def _flooding(self) -> bool:
        """True if this peer sends more control messages than any client would."""
        t = time.monotonic()
        if t - self._rate_window >= 1.0:
            self._rate_window, self._rate_count = t, 0
        self._rate_count += 1
        if self._rate_count == MAX_MSGS_PER_SEC + 1:
            log.warning("peer %s floods control messages; dropping", self.peer_name or "?")
        return self._rate_count > MAX_MSGS_PER_SEC

    async def _closed_once(self, reason: str):
        if self._closed:
            return
        self._closed = True
        await self._on_closed(self, reason)

    # -- signaling -------------------------------------------------------
    async def make_offer(self, **extra) -> str:
        await self.pc.setLocalDescription(await self.pc.createOffer())
        return codes.encode("offer", self.pc.localDescription.sdp, **extra)

    async def accept_offer(self, offer: dict, **extra) -> str:
        await self.pc.setRemoteDescription(RTCSessionDescription(sdp=offer["s"], type="offer"))
        await self.pc.setLocalDescription(await self.pc.createAnswer())
        return codes.encode("answer", self.pc.localDescription.sdp, **extra)

    async def accept_answer(self, answer: dict):
        await self.pc.setRemoteDescription(RTCSessionDescription(sdp=answer["s"], type="answer"))

    # -- sending ---------------------------------------------------------
    @property
    def is_open(self) -> bool:
        return not self._closed and self.control.readyState == "open"

    def send(self, msg: dict) -> None:
        if self.is_open:
            try:
                self.control.send(json.dumps(msg, separators=(",", ":")))
            except Exception as e:  # noqa: BLE001
                log.debug("send failed: %s", e)

    async def send_binary(self, data: bytes) -> bool:
        """Send with backpressure. Returns False if the link is gone."""
        while self.file.bufferedAmount > FILE_HIGH_WATER:
            if not self.is_open:
                return False
            self._low.clear()
            try:
                await asyncio.wait_for(self._low.wait(), 1.0)
            except asyncio.TimeoutError:
                pass
        if not self.is_open or self.file.readyState != "open":
            return False
        self.file.send(data)
        return True

    async def close(self):
        await self._closed_once("Verbindung beendet")
        try:
            await self.pc.close()
        except Exception:  # noqa: BLE001
            pass
