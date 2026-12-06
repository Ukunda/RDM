# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Running & Building

```bash
# Run from source
python random_clip_player.py
python random_clip_player.py --debug   # verbose logging + diagnostics

# Windows executable build (Nuitka via PyInstaller spec)
build.bat

# Ensure lib/mpv-1.dll exists first (Windows)
python scripts/download_mpv.py
```

**Server (legacy Watch Together, being replaced by P2P):**
```bash
cd server
cp .env.example .env
docker compose up -d
# or: python server.py  (runs on 0.0.0.0:8765)
```

Tests exist only for the P2P Watch Together code (`tests/`):
```bash
pip install pytest
python -m pytest tests -q
```
Everything else is validated by running the app.

## Architecture

The client app:
- `random_clip_player.py` (~6000 LOC) — all UI, playback, and file management
- `p2p/` + `p2p_panel.py` — **P2P Watch Together** (WebRTC, no server). The current multiplayer design
- `session_client.py` (~1100 LOC) — legacy server-based Watch Together (WebSocket + HTTP)
- `medal_collections.py` — optional Medal.tv collection filter (Windows)

The legacy server is a standalone FastAPI app in `server/server.py`. It was hosted on Hetzner, which is gone; it's kept until P2P replaces it.

### Key Classes (random_clip_player.py)

| Class | Purpose |
|---|---|
| `ConfigManager` (line ~137) | JSON config with debounced saves, deep-merge for upgrades |
| `VideoPlayer` (line ~3016) | QMainWindow — owns the MPV player, queue, and all UI |
| `SettingsDialog` (line ~489) | Preferences + keybind remapping |
| `SessionPanel` (line ~1595) | Watch Together sidebar |
| `TransferOverlay` (line ~940) | Upload/download progress overlay |
| `UpdateChecker` (line ~2786) | GitHub release polling + in-place EXE swap (Windows) |

### Config & Keybinds Flow

1. `ConfigManager.default_config["keybinds"]` stores key names as strings (e.g. `"P"`, `"Space"`)
2. `SettingsDialog` exposes them via `KeybindButton` widgets — rebinding auto-swaps conflicting keys
3. `VideoPlayer._setup_keyboard_shortcuts()` builds a `key_map` (string → `Qt.Key`) and `action_map` (action id → callback), then creates `QShortcut` instances
4. To add a new keybind: add to `default_config["keybinds"]`, `SettingsDialog.KEYBIND_LABELS`, and `action_map`

### MPV Integration

- `LC_NUMERIC` must be set to `"C"` before importing `mpv` (line ~22) — libmpv requirement
- Windows: `lib/mpv-1.dll` added to `PATH` at startup (line ~55)
- macOS: patches `ctypes.util.find_library` to find bundled `libmpv.dylib` (line ~60)
- MPV property observers run on a background thread. All results are routed to the Qt main thread via `PlayerSignals` Qt signals (`time_updated`, `eof_reached`, etc.) — never touch UI widgets directly from an MPV callback

### Watch Together (P2P) — current

**Full design: [`docs/p2p-watch-together.md`](docs/p2p-watch-together.md).** Read it before changing anything in `p2p/` or `p2p_panel.py`. Short version:

- Star topology over WebRTC (aiortc): every guest has one link to the host. Connection is set up by copy-pasting `RCP1-…` offer/answer codes (no signaling server). STUN only by default; optional TURN via config key `p2p`
- The host is the only authority. Everyone (host UI included) sends absolute `Intent`s; the host's `HostAuthority` applies them in order and broadcasts a versioned `PlaybackState` anchored to host time
- Each client follows the state with `Follower` (250 ms tick): speed nudge ±5 % for small drift, one seek above 1 s, never seek while buffering. Applying state never sends a message (no echo loops)
- Next clip comes round-robin from participants' own libraries; files are relayed through the host and can play while still downloading (`appending://`). `ReadyGate` starts a clip only when everyone can play without stalling
- Big clips are re-encoded to a smaller *watch copy* before sharing (`p2p/watchcopy.py`: PyAV — already an aiortc dependency — HEVC on the GPU first, libx264 fallback), in a worker thread. Drag & drop onto the P2P panel shares a clip immediately
- `p2p/` is Qt-free and runs on its own asyncio `LoopThread`; `p2p_panel._Bridge` re-emits events as Qt signals
- In `random_clip_player.py`, input handlers check `_p2p_active()` first and forward to `self._p2p.user_*()`

### Watch Together (legacy server mode)

Uses `SessionPhase` enum (`IDLE → UPLOADING → DOWNLOADING → READY_WAIT → SYNCING`) to gate state transitions. Key flow:

1. **Upload:** Chunked 5 MB chunks via `/init-chunked-upload` → `/upload/{id}/{index}` → `/complete`. Resumable via GET `/upload/{id}/status`
2. **Ready-sync:** Server waits for all users to send `ready` → broadcasts `all_ready` → synchronized play starts
3. **Prefetch:** After a clip starts playing, the next clip is pre-uploaded in background; a cache hit skips the upload entirely on `play_next`
4. **Desync correction:** 5-second heartbeat with RTT-compensated position sync

`SessionClient` communicates with `VideoPlayer` exclusively via Qt signals (defined in `SessionSignals`). `VideoPlayer` never calls blocking network code on the main thread.

### Thread Safety Rule

Long operations (network, file I/O) must run in `QThread` or `threading.Thread`. Results come back via Qt signals. This is the established pattern throughout — follow it when adding new async operations.

## Notable Implementation Details

- Config is stored in `%APPDATA%/RandomClipPlayer/config.json` (Windows) / `~/Library/Application Support/RandomClipPlayer/` (macOS)
- `ConfigManager` uses a 500 ms debounce timer to batch rapid writes (e.g. slider drags)
- `dislike_action` config key controls whether blocked clips go to `.trash/` subfolder (recoverable) or just the blacklist
- `_playing_remote_clip` flag disables like/block/move actions during Watch Together playback — check this before file operations on `self.current_video`
- The control button bar supports Alt+drag reordering; button order is persisted in config

## Open Work (TODO.md)

- **Module split** (`random_clip_player.py` → `config.py`, `widgets.py`, `session_panel.py`, `player.py`, `main.py`) is planned post-feature-freeze — do not refactor prematurely
- Finish P2P Watch Together: merge, TURN settings UI, then remove the legacy server mode (`session_client.py`, `server/`, `SessionPhase`)
- Video queue with visible drag-to-reorder widget
