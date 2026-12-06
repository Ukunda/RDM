"""Read Medal.tv clip collections from Medal's local SQLite database.

Medal (Windows) keeps a per-user database at %APPDATA%/Medal/medal-<userId>.db.
Each row in ``contents`` has the clip's ``video_path`` and a ``metadata`` blob in
an undocumented binary key/value encoding. The clip's collections appear there as
``collections`` -> list of {collectionId, name}.

This module is pure Python (no Qt) and never writes to Medal's files: the database
is copied to a temp dir first, because Medal keeps it open while running.
Any parse problem results in an empty result rather than an exception.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

_DB_NAME_RE = re.compile(r"^medal-\d+\.db$", re.IGNORECASE)

# Keys as they appear in the blob: a tag byte encoding the string length, then UTF-8.
_KEY_COLLECTIONS = b"\xb7collections"      # 11-char key
_KEY_COLLECTION_ID = b"\xc7\x0ccollectionId"  # 12-char key (long-form length)
_KEY_NAME = b"\x47name"                     # 4-char key
_KEY_REMOTE = b"remoteContent"


@dataclass
class MedalCollection:
    id: str
    name: str
    paths: set[str] = field(default_factory=set)  # normalized (normcase) clip paths


def normalize_path(p: str) -> str:
    return os.path.normcase(os.path.normpath(p))


def find_medal_db() -> Path | None:
    """Return the most recently modified medal-<userId>.db, or None."""
    if sys.platform != "win32":
        return None
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    medal_dir = Path(appdata) / "Medal"
    if not medal_dir.is_dir():
        return None
    candidates = [p for p in medal_dir.iterdir() if p.is_file() and _DB_NAME_RE.match(p.name)]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def _read_str(blob: bytes, i: int) -> tuple[str | None, int]:
    """Decode a length-tagged string starting at blob[i]."""
    if i >= len(blob):
        return None, i
    tag = blob[i]
    if tag == 0xC7:  # 1-byte length follows
        if i + 1 >= len(blob):
            return None, i
        n, start = blob[i + 1], i + 2
    elif tag == 0xD7:  # 2-byte little-endian length follows
        n, start = int.from_bytes(blob[i + 1:i + 3], "little"), i + 3
    elif tag & 0x0F == 0x07 and (tag >> 4) < 12:  # short string, length in high nibble
        n, start = tag >> 4, i + 1
    else:
        return None, i
    end = start + n
    if end > len(blob):
        return None, i
    return blob[start:end].decode("utf-8", "replace"), end


def parse_collections(blob: bytes) -> list[tuple[str, str]]:
    """Extract (collectionId, name) pairs from one clip's metadata blob."""
    k = blob.find(_KEY_COLLECTIONS)
    if k < 0:
        return []
    # Only the local "collections" field: stop before the embedded remote copy.
    stop = blob.find(_KEY_REMOTE, k)
    region = blob[k:stop] if stop > 0 else blob[k:]
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    i = 0
    while True:
        i = region.find(_KEY_COLLECTION_ID, i)
        if i < 0:
            break
        cid, j = _read_str(region, i + len(_KEY_COLLECTION_ID))
        if cid and region[j:j + len(_KEY_NAME)] == _KEY_NAME:
            name, j = _read_str(region, j + len(_KEY_NAME))
            if name and cid not in seen:
                seen.add(cid)
                out.append((cid, name))
        i = max(j, i + 1)
    return out


def load_collections(db_path: Path | None = None) -> list[MedalCollection]:
    """Load all Medal collections with their clip paths, sorted by name.

    Returns [] if Medal or its database is unavailable or unreadable.
    """
    db_path = db_path or find_medal_db()
    if not db_path:
        return []
    tmpdir = tempfile.mkdtemp(prefix="rdm_medal_")
    try:
        copy = Path(tmpdir) / db_path.name
        shutil.copy2(db_path, copy)
        for suffix in ("-wal", "-shm"):
            side = db_path.with_name(db_path.name + suffix)
            if side.exists():
                shutil.copy2(side, copy.with_name(copy.name + suffix))
        conn = sqlite3.connect(str(copy))
        try:
            by_id: dict[str, MedalCollection] = {}
            rows = conn.execute(
                "SELECT video_path, metadata FROM contents WHERE video_path IS NOT NULL"
            )
            for video_path, blob in rows:
                if not isinstance(blob, (bytes, bytearray)):
                    continue
                for cid, name in parse_collections(bytes(blob)):
                    col = by_id.setdefault(cid, MedalCollection(cid, name))
                    col.paths.add(normalize_path(video_path))
        finally:
            conn.close()
        return sorted(by_id.values(), key=lambda c: c.name.lower())
    except Exception as e:
        logger.warning("Could not read Medal collections from %s: %s", db_path, e)
        return []
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    for c in load_collections():
        print(f"{c.name:30} {len(c.paths):5}  ({c.id})")
