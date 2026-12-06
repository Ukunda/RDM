"""Copy-paste connection codes (manual WebRTC signaling, no server).

A code is ``RCP1-`` + base64url(zlib(json)). aiortc gathers all ICE
candidates before ``localDescription`` is available, so one code per
direction is enough (no trickle ICE).
"""

from __future__ import annotations

import base64
import json
import re
import zlib

PREFIX = "RCP1-"
MAX_CODE_CHARS = 20_000        # a real code is ~1-3k characters
MAX_DECODED = 64 * 1024        # guards against a zip bomb pasted as a code

# SDP lines that are not needed for a data-channel-only connection and only
# make the code longer.
_DROP = re.compile(r"^a=(extmap|rtcp-fb|ssrc|msid|fmtp|rtpmap)[:\-]")


class CodeError(ValueError):
    pass


def _slim_sdp(sdp: str) -> str:
    return "\r\n".join(l for l in sdp.splitlines() if l and not _DROP.match(l)) + "\r\n"


def encode(kind: str, sdp: str, **extra) -> str:
    """kind: 'offer' or 'answer'. extra: small metadata (name, invite id)."""
    payload = {"k": kind, "s": _slim_sdp(sdp), **extra}
    raw = json.dumps(payload, separators=(",", ":")).encode()
    packed = zlib.compress(raw, 9)
    return PREFIX + base64.urlsafe_b64encode(packed).decode().rstrip("=")


def decode(code: str) -> dict:
    code = "".join(code.split())  # tolerate line breaks from chat apps
    if code.startswith("`") and code.endswith("`"):
        code = code.strip("`")
    if not code.startswith(PREFIX):
        raise CodeError("Das ist kein RandomClipPlayer-Code.")
    if len(code) > MAX_CODE_CHARS:
        raise CodeError("Der Code ist viel zu lang.")
    body = code[len(PREFIX):]
    body += "=" * (-len(body) % 4)
    try:
        d = zlib.decompressobj()
        raw = d.decompress(base64.urlsafe_b64decode(body), MAX_DECODED)
        if d.unconsumed_tail:
            raise CodeError("Der Code ist ungültig.")
        data = json.loads(raw)
    except CodeError:
        raise
    except Exception as e:  # noqa: BLE001
        raise CodeError("Der Code ist unvollständig oder beschädigt.") from e
    if not isinstance(data, dict) or data.get("k") not in ("offer", "answer") \
            or not isinstance(data.get("s"), str):
        raise CodeError("Der Code ist ungültig.")
    for key in ("i", "n"):
        if key in data and not isinstance(data[key], str):
            raise CodeError("Der Code ist ungültig.")
    return data
