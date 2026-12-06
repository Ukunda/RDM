"""Clip files: quick IDs, MP4 probing, and a store of (possibly growing) files.

Every node keeps its copies of shared clips in a ``ClipStore``. A clip that
is still arriving is a growing file; readers can ``await wait_for(offset)``
to stream it onward while it downloads. This is how the host relays a
guest's clip to the other guests without waiting for the full upload, and
how mpv can start on a partial file (``appending://`` protocol).
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import os
import re
import struct
import time
import shutil
from dataclasses import dataclass, field
from typing import Optional

QUICK_ID_SPAN = 1024 * 1024

# Limits for metadata that comes from other peers (never trust it).
MAX_CLIP_SIZE = 8 * 1024 ** 3                     # 8 GiB
CACHE_LIMIT = 5 * 1024 ** 3                       # received clips kept on disk
DISK_RESERVE = 1024 ** 3                          # always leave 1 GiB free
_CLIP_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SAFE_EXTS = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".wmv", ".flv",
              ".ts", ".mts", ".mpg", ".mpeg", ".3gp"}
_BAD_NAME_CHARS = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')


class BadMeta(ValueError):
    """Clip metadata from a peer failed validation."""


def valid_clip_id(clip_id) -> bool:
    return isinstance(clip_id, str) and bool(_CLIP_ID_RE.match(clip_id))


def safe_name(name) -> str:
    """Display name only: no folders, no control/reserved characters."""
    name = os.path.basename(str(name or "").replace("\\", "/"))
    name = _BAD_NAME_CHARS.sub("_", name).strip(" .")
    return name[:120] or "clip"


def clean_text(text, limit: int = 40) -> str:
    """A peer's display text (user name): no control characters, no '<'/'>'
    (Qt labels would render it as HTML), limited length."""
    text = "".join(ch for ch in str(text or "") if ch.isprintable() and ch not in "<>")
    return text.strip()[:limit]


def safe_ext(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    return ext if ext in _SAFE_EXTS else ".bin"


def quick_clip_id(path: str) -> str:
    """Fast content ID: hash of size + first and last 1 MB (not the whole file).

    Large clips would otherwise need several seconds of hashing before anyone
    sees anything. Transfer integrity is guaranteed by the reliable, ordered
    data channel plus a size check.
    """
    size = os.path.getsize(path)
    h = hashlib.sha256(str(size).encode())
    with open(path, "rb") as f:
        h.update(f.read(QUICK_ID_SPAN))
        if size > QUICK_ID_SPAN:
            f.seek(max(QUICK_ID_SPAN, size - QUICK_ID_SPAN))
            h.update(f.read(QUICK_ID_SPAN))
    return h.hexdigest()[:32]


def probe_media(path: str) -> tuple[bool, Optional[float]]:
    """Return (streamable, duration_seconds) without decoding.

    MP4/MOV: streamable only if the ``moov`` atom comes before ``mdat``
    ("faststart"); duration from ``mvhd``. MKV/WebM are treated as
    streamable with unknown duration (→ the ReadyGate waits for the full
    file unless a duration is supplied elsewhere). Everything else: not
    streamable, unknown duration.
    """
    ext = os.path.splitext(path)[1].lower()
    if ext in (".mp4", ".m4v", ".mov"):
        try:
            return _probe_mp4(path)
        except Exception:  # noqa: BLE001
            return False, None
    if ext in (".mkv", ".webm"):
        return True, None
    return False, None


def _probe_mp4(path: str) -> tuple[bool, Optional[float]]:
    size = os.path.getsize(path)
    streamable = False
    duration = None
    seen_mdat = False
    with open(path, "rb") as f:
        pos = 0
        while pos + 8 <= size:
            f.seek(pos)
            hdr = f.read(8)
            if len(hdr) < 8:
                break
            box_size, box_type = struct.unpack(">I4s", hdr)
            header_len = 8
            if box_size == 1:
                box_size = struct.unpack(">Q", f.read(8))[0]
                header_len = 16
            elif box_size == 0:
                box_size = size - pos
            if box_size < header_len:
                break
            if box_type == b"mdat":
                seen_mdat = True
            elif box_type == b"moov":
                streamable = not seen_mdat
                duration = _mvhd_duration(f, pos + header_len, pos + box_size)
            pos += box_size
    return streamable, duration


def _mvhd_duration(f, start: int, end: int) -> Optional[float]:
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        box_size, box_type = struct.unpack(">I4s", f.read(8))
        if box_size < 8:
            return None
        if box_type == b"mvhd":
            version = f.read(1)[0]
            f.read(3)
            if version == 1:
                f.read(16)
                timescale, dur = struct.unpack(">IQ", f.read(12))
            else:
                f.read(8)
                timescale, dur = struct.unpack(">II", f.read(8))
            return dur / timescale if timescale else None
        pos += box_size
    return None


@dataclass
class ClipMeta:
    clip_id: str
    name: str
    size: int
    owner: str                    # user id of whoever has the original
    owner_name: str = ""
    streamable: bool = False
    duration: Optional[float] = None

    def to_msg(self) -> dict:
        return {"clip_id": self.clip_id, "name": self.name, "size": self.size,
                "owner": self.owner, "owner_name": self.owner_name,
                "streamable": self.streamable, "duration": self.duration}

    @staticmethod
    def from_msg(m: dict) -> "ClipMeta":
        """Parse and validate metadata from a peer. Raises BadMeta."""
        if not isinstance(m, dict):
            raise BadMeta("not an object")
        clip_id = m.get("clip_id")
        if not valid_clip_id(clip_id):
            raise BadMeta("bad clip id")
        try:
            size = int(m.get("size"))
        except (TypeError, ValueError):
            raise BadMeta("bad size") from None
        if not 0 < size <= MAX_CLIP_SIZE:
            raise BadMeta("bad size")
        duration = m.get("duration")
        if duration is not None:
            try:
                duration = float(duration)
            except (TypeError, ValueError):
                duration = None
            if duration is not None and (not math.isfinite(duration) or not 0 < duration < 86400):
                duration = None
        return ClipMeta(clip_id=clip_id, name=safe_name(m.get("name")), size=size,
                        owner=str(m.get("owner", ""))[:16],
                        owner_name=clean_text(m.get("owner_name", "")),
                        streamable=bool(m.get("streamable")),
                        duration=duration)


@dataclass
class ClipFile:
    meta: ClipMeta
    path: str
    received: int = 0                       # contiguous bytes on disk
    rate: float = 0.0                       # smoothed bytes/s
    _last_t: float = field(default_factory=time.time)
    _last_bytes: int = 0
    _cond: Optional[asyncio.Condition] = None
    _fh: Optional[object] = None

    @property
    def complete(self) -> bool:
        return self.received >= self.meta.size

    def cond(self) -> asyncio.Condition:
        if self._cond is None:
            self._cond = asyncio.Condition()
        return self._cond


class ClipStore:
    """Clip files on this node. Must be used from the asyncio loop thread."""

    def __init__(self, cache_dir: str):
        self.cache_dir = cache_dir
        os.makedirs(cache_dir, exist_ok=True)
        self.clips: dict[str, ClipFile] = {}

    # -- adding ----------------------------------------------------------
    def add_local(self, meta: ClipMeta, path: str) -> ClipFile:
        cf = ClipFile(meta=meta, path=path, received=meta.size)
        self.clips[meta.clip_id] = cf
        return cf

    def ensure_incoming(self, meta: ClipMeta) -> ClipFile:
        """Get or create the (partial) local copy of a remote clip."""
        cf = self.clips.get(meta.clip_id)
        if cf is not None:
            return cf
        if not valid_clip_id(meta.clip_id):        # file name comes from it
            raise BadMeta("bad clip id")
        final = os.path.join(self.cache_dir, meta.clip_id + safe_ext(meta.name))
        part = final + ".part"
        if os.path.exists(final) and os.path.getsize(final) == meta.size:
            cf = ClipFile(meta=meta, path=final, received=meta.size)   # cache hit
        else:
            received = os.path.getsize(part) if os.path.exists(part) else 0
            received = min(received, meta.size)
            cf = ClipFile(meta=meta, path=part, received=received)       # resume
            cf._last_bytes = received
        self.clips[meta.clip_id] = cf
        return cf

    def get(self, clip_id: str) -> Optional[ClipFile]:
        return self.clips.get(clip_id)

    def has_room_for(self, meta: ClipMeta) -> bool:
        """Enough free disk space to receive this clip?"""
        cf = self.clips.get(meta.clip_id)
        missing = meta.size - (cf.received if cf else 0)
        try:
            free = shutil.disk_usage(self.cache_dir).free
        except OSError:
            return True
        return free - missing > DISK_RESERVE

    def forget(self, clip_id: str) -> None:
        """Stop tracking a clip (closes its file; keeps it on disk)."""
        cf = self.clips.pop(clip_id, None)
        if cf is not None and cf._fh is not None:
            cf._fh.close()
            cf._fh = None

    def prune(self, keep: set, limit: int = CACHE_LIMIT) -> None:
        """Delete the oldest received clips until the cache is under ``limit``.

        Only touches files directly in the cache folder (received clips and
        their ``.part`` files) — never originals, never clips in ``keep``,
        never a file that is still being written.
        """
        busy = {cf.path for cf in self.clips.values()
                if cf.meta.clip_id in keep or cf._fh is not None}
        files = []
        for entry in os.scandir(self.cache_dir):
            if not entry.is_file():
                continue
            stem = entry.name.split(".", 1)[0]
            if entry.path in busy or stem in keep or not valid_clip_id(stem):
                continue
            st = entry.stat()
            files.append((st.st_mtime, st.st_size, entry.path, stem))
        total = sum(f[1] for f in files)
        for _, size, path, stem in sorted(files):
            if total <= limit:
                break
            try:
                os.remove(path)
                total -= size
                cf = self.clips.get(stem)
                if cf is not None and cf.path == path:
                    del self.clips[stem]
            except OSError:
                pass

    # -- writing (receiver) ---------------------------------------------
    async def write_chunk(self, clip_id: str, offset: int, data: bytes) -> Optional[ClipFile]:
        cf = self.clips.get(clip_id)
        if cf is None or cf.complete or offset != cf.received or not data:
            return cf  # unknown, done, or out of order (ignored; ordered channel)
        data = data[:cf.meta.size - cf.received]   # never write past the end
        if cf._fh is None:
            cf._fh = open(cf.path, "r+b" if os.path.exists(cf.path) else "wb")
        fh = cf._fh
        fh.seek(offset)
        fh.write(data)
        fh.flush()
        cf.received += len(data)
        self._update_rate(cf)
        if cf.complete:
            self._finish(cf)
        async with cf.cond():
            cf.cond().notify_all()
        return cf

    def _update_rate(self, cf: ClipFile) -> None:
        t = time.time()
        dt = t - cf._last_t
        if dt >= 0.5:
            inst = (cf.received - cf._last_bytes) / dt
            cf.rate = inst if cf.rate == 0 else 0.7 * cf.rate + 0.3 * inst
            cf._last_t, cf._last_bytes = t, cf.received

    def _finish(self, cf: ClipFile) -> None:
        if cf._fh is not None:
            cf._fh.close()
            cf._fh = None
        if cf.path.endswith(".part"):
            final = cf.path[:-5]
            try:
                os.replace(cf.path, final)
                cf.path = final
            except OSError:
                pass  # keep playing from .part; mpv has it open on Windows

    def close(self) -> None:
        for cf in self.clips.values():
            if cf._fh is not None:
                cf._fh.close()
                cf._fh = None

    # -- reading (sender / relay) --------------------------------------
    async def wait_for(self, clip_id: str, offset: int) -> int:
        """Wait until bytes beyond ``offset`` exist. Returns available end."""
        cf = self.clips[clip_id]
        async with cf.cond():
            await cf.cond().wait_for(lambda: cf.received > offset or cf.complete)
        return cf.received
