"""Watch copies: shrink big clips before sharing them.

A 500 MB Medal clip is ~45 Mbit/s — far more than a home upload split
between several viewers. Re-encoding it to ~6 Mbit/s HEVC (or ~10 Mbit/s
H.264 as fallback) at max 1080p makes it 5-8x smaller, so it streams right
away, and it looks nearly the same in a watch party. The owner's original
file is never changed.

Uses PyAV, which aiortc already depends on: its wheels ship the FFmpeg
libraries with NVENC / QuickSync / AMF and libx264, so nothing extra has to
be downloaded or bundled.

No Qt here. Everything blocks, so call it from a worker thread.
"""

from __future__ import annotations

import logging
import os
import threading
from fractions import Fraction
from typing import Callable, Optional

import av

from .clips import probe_media, quick_clip_id

log = logging.getLogger("rdm.p2p")

WATCH_CACHE_LIMIT = 3 * 1024 ** 3   # keep at most this much in p2p_cache/watch

# When is a watch copy worth it?
MIN_SIZE = 30 * 1024 * 1024          # smaller files transfer fast anyway
MAX_BITRATE = 16_000_000             # bits/s; above this, shrink
TARGET_HEIGHT = 1080
AUDIO_BITRATE = 160_000

HEVC_RATE = {"b": "6M", "maxrate": "8M", "bufsize": "16M"}
H264_RATE = {"b": "10M", "maxrate": "12M", "bufsize": "20M"}

# Best first: HEVC on the GPU (smallest for the quality, fast), then H.264 on
# the GPU, then H.264 on the CPU. CPU HEVC (x265) is left out: too slow.
# (codec, pixel format, options)
ENCODERS = [
    ("hevc_nvenc", "yuv420p", {"preset": "p4", "rc": "vbr", "cq": "28", **HEVC_RATE}),
    ("hevc_qsv", "nv12", {"preset": "faster", **HEVC_RATE}),
    ("hevc_amf", "nv12", {"quality": "speed", "rc": "vbr_peak", **HEVC_RATE}),
    ("h264_nvenc", "yuv420p", {"preset": "p4", "rc": "vbr", "cq": "23", **H264_RATE}),
    ("h264_qsv", "nv12", {"preset": "faster", **H264_RATE}),
    ("h264_amf", "nv12", {"quality": "speed", "rc": "vbr_peak", **H264_RATE}),
    ("libx264", "yuv420p", {"preset": "veryfast", "crf": "22",
                            "maxrate": H264_RATE["maxrate"], "bufsize": H264_RATE["bufsize"]}),
]

_encoder_choice: Optional[tuple] = None
_encoder_checked = False
_encoder_lock = threading.Lock()


class WatchCopyError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Encoder choice
# ---------------------------------------------------------------------------

def _encoder_works(name: str, pix_fmt: str, options: dict) -> bool:
    """Open the encoder and push a few frames through it (GPU may be missing)."""
    try:
        ctx = av.CodecContext.create(name, "w")
        ctx.width, ctx.height = 320, 240
        ctx.pix_fmt = pix_fmt
        ctx.time_base = Fraction(1, 30)
        ctx.framerate = Fraction(30, 1)
        ctx.options = dict(options)
        ctx.open()
        for i in range(3):
            frame = av.VideoFrame(320, 240, "yuv420p").reformat(format=pix_fmt)
            frame.pts = i
            ctx.encode(frame)
        ctx.encode(None)
        return True
    except Exception as e:  # noqa: BLE001 — any failure means "not usable here"
        log.debug("encoder %s unusable: %s", name, e)
        return False


def pick_encoder() -> Optional[tuple]:
    """(codec, pix_fmt, options) of the best encoder on this PC. Cached."""
    global _encoder_choice, _encoder_checked
    with _encoder_lock:
        if not _encoder_checked:
            available = av.codecs_available
            for name, pix_fmt, options in ENCODERS:
                if name in available and _encoder_works(name, pix_fmt, options):
                    _encoder_choice = (name, pix_fmt, options)
                    break
            _encoder_checked = True
            log.info("watch copy encoder: %s", _encoder_choice[0] if _encoder_choice else "none")
        return _encoder_choice


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------

def media_duration(path: str) -> Optional[float]:
    """Duration in seconds (MP4 header first, container as fallback)."""
    _, duration = probe_media(path)
    if duration:
        return duration
    try:
        with av.open(path) as c:
            if c.duration:
                return c.duration / av.time_base
    except Exception:  # noqa: BLE001
        pass
    return None


def needs_watch_copy(path: str, duration: Optional[float]) -> bool:
    """Big, high-bitrate or not streamable → worth shrinking."""
    size = os.path.getsize(path)
    if size < MIN_SIZE:
        return False
    streamable, _ = probe_media(path)
    if not streamable or not duration:
        return True
    return size * 8 / duration > MAX_BITRATE


def watch_copy_path(cache_dir: str, src: str) -> str:
    return os.path.join(cache_dir, "watch", quick_clip_id(src) + ".mp4")


# ---------------------------------------------------------------------------
# Encoding
# ---------------------------------------------------------------------------

def make_watch_copy(src: str, cache_dir: str,
                    progress: Optional[Callable[[float], None]] = None,
                    cancel: Optional[threading.Event] = None) -> Optional[str]:
    """Return the path of a watch copy of ``src``, or None if not needed.

    Reuses an earlier copy of the same clip. Raises WatchCopyError on failure
    (the caller should then share the original).
    """
    duration = media_duration(src)
    if not needs_watch_copy(src, duration):
        return None
    dst = watch_copy_path(cache_dir, src)
    if os.path.isfile(dst) and os.path.getsize(dst) > 0:
        return dst
    enc = pick_encoder()
    if enc is None:
        raise WatchCopyError("Kein funktionierender Video-Encoder gefunden.")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    # Unique temp name: the same clip may be encoded twice at once
    # (prepared as next *and* dragged in).
    tmp = f"{dst}.{os.getpid()}-{threading.get_ident()}.tmp.mp4"
    try:
        _transcode(src, tmp, enc, duration, progress, cancel)
    except WatchCopyError:
        _remove(tmp)
        raise
    except Exception as e:  # noqa: BLE001
        _remove(tmp)
        raise WatchCopyError(f"Verkleinern fehlgeschlagen ({enc[0]}): {e}") from e
    os.replace(tmp, dst)
    prune_watch_copies(cache_dir, keep=dst)
    log.info("watch copy %s: %.0f MB -> %.0f MB (%s)", os.path.basename(src),
             os.path.getsize(src) / 1e6, os.path.getsize(dst) / 1e6, enc[0])
    return dst


def _transcode(src: str, dst: str, enc: tuple, duration: Optional[float],
               progress, cancel) -> None:
    name, pix_fmt, options = enc
    with av.open(src) as inp, av.open(dst, "w", format="mp4",
                                      options={"movflags": "+faststart"}) as out:
        vin = next((s for s in inp.streams.video), None)
        if vin is None:
            raise WatchCopyError("Keine Videospur.")
        ain = next((s for s in inp.streams.audio), None)
        vin.thread_type = "AUTO"

        w, h = vin.codec_context.width, vin.codec_context.height
        if h > TARGET_HEIGHT:
            w, h = int(round(w * TARGET_HEIGHT / h / 2)) * 2, TARGET_HEIGHT
        rate = vin.average_rate or vin.guessed_rate or Fraction(60, 1)

        vout = out.add_stream(name, rate=rate)
        vout.width, vout.height = w, h
        vout.pix_fmt = pix_fmt
        vout.time_base = vin.time_base
        vout.codec_context.time_base = vin.time_base
        vout.codec_context.options = dict(options)
        if name.startswith("hevc"):
            vout.codec_tag = "hvc1"   # the tag players expect for HEVC in MP4

        aout = None
        resampler = None
        if ain is not None:
            if ain.codec_context.name == "aac":
                aout = out.add_stream_from_template(ain)       # copy as is
            else:
                aout = out.add_stream("aac", rate=48000)
                aout.bit_rate = AUDIO_BITRATE
                resampler = av.AudioResampler(format="fltp", layout="stereo", rate=48000)

        streams = [vin] + ([ain] if ain is not None else [])
        last_report = -1.0
        for packet in inp.demux(*streams):
            if cancel is not None and cancel.is_set():
                raise WatchCopyError("Abgebrochen.")
            if packet.stream is ain and resampler is None:
                if packet.dts is None:
                    continue
                packet.stream = aout
                out.mux(packet)
                continue
            for frame in packet.decode():
                if packet.stream is vin:
                    pts, tb = frame.pts, frame.time_base
                    if (frame.width, frame.height) != (w, h) or frame.format.name != pix_fmt:
                        frame = frame.reformat(width=w, height=h, format=pix_fmt)
                        frame.pts, frame.time_base = pts, tb
                    out.mux(vout.encode(frame))
                    if progress and duration and pts is not None and tb:
                        done = min(1.0, float(pts * tb) / duration)
                        if done - last_report >= 0.01:
                            last_report = done
                            progress(done)
                else:
                    frame.pts = None
                    for rf in resampler.resample(frame):
                        out.mux(aout.encode(rf))
        out.mux(vout.encode(None))
        if resampler is not None:
            for rf in resampler.resample(None):
                out.mux(aout.encode(rf))
            out.mux(aout.encode(None))
    if progress:
        progress(1.0)


def prune_watch_copies(cache_dir: str, keep: str = "",
                       limit: int = WATCH_CACHE_LIMIT) -> None:
    """Delete the oldest watch copies until the folder is under ``limit``."""
    folder = os.path.join(cache_dir, "watch")
    try:
        entries = [e for e in os.scandir(folder)
                   if e.is_file() and e.name.endswith(".mp4") and ".tmp" not in e.name
                   and os.path.normcase(e.path) != os.path.normcase(keep)]
    except OSError:
        return
    files = sorted((e.stat().st_mtime, e.stat().st_size, e.path) for e in entries)
    total = sum(f[1] for f in files) + (os.path.getsize(keep) if keep and os.path.isfile(keep) else 0)
    for _, size, path in files:
        if total <= limit:
            break
        try:
            os.remove(path)
            total -= size
        except OSError:
            pass                      # in use (being sent or played): skip


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass
