# Changelog

## [5.1.0] - 2026-12-06

### Added
- **Watch Together: whose clips are used.** The host can choose "Auch Clips der Gäste verwenden" (on) or use only their own clips (off).
- **Guests opt in to share their clips** ("Meine Clips in die Runde geben", off by default). Only guests who opted in are asked for the next clip; the user list marks them with 📂. Drag & drop still works for everyone.

### Fixed
- **Autoplay in Watch Together:** a guest switching on Auto did nothing (only the host's own setting counted). Autoplay is now a setting of the whole round: anyone can switch it, everyone's Auto button shows it, and the activity log says who changed it. Leaving the round restores your own setting.
- The **A** key did not toggle autoplay at all (it only re-read the button).
- Watch Together no longer stops with "Mischt eure Listen neu" when someone's list is used up; their list is reshuffled, like in solo mode.

## [5.0.1] - 2026-12-06

### Removed
- The old server-based Watch Together (Session → Toggle Session Panel). Its server is gone, so it could not work anymore. The code is archived in `legacy/server_mode/` for reference and is no longer part of the app.

### Changed
- Session → **Watch Together** is now on **Ctrl+T** (was Ctrl+Shift+T).
- Viewer startup mode ("Nur zuschauen") opens the Watch Together panel.
- Scroll-wheel speed changes are shared in a Watch Together session.

### Fixed
- Frame step, skip and seeking after Stop (no clip loaded) no longer throw errors.
- Watch Together clock sync could be off by 0.1-0.25 s when the first time checks happened during a file transfer; it now only trusts the fastest round trips.

## [5.0.0] - 2026-12-06

Watch Together no longer needs a server: it now runs peer-to-peer.

### Added
- **P2P Watch Together** (Session → Watch Together (P2P), Ctrl+Shift+T): direct WebRTC connections, set up by copy-pasting codes — no server to host. The host is the single authority over playback; everyone else sends requests, so several people using the controls at once can't desync each other. Design: `docs/p2p-watch-together.md`.
- **Watch copies:** big clips (> ~16 Mbit/s) are re-encoded to 1080p HEVC (~6 Mbit/s) on the GPU before sharing — 5-8x smaller, so they stream right away. Uses PyAV (comes with aiortc); nothing to download. Can be switched off in the panel.
- **Prefetch:** the next clip downloads in the background while the current one plays, so Next starts almost instantly.
- **Drag & drop** a video onto the P2P panel to show it to everyone immediately — also while another clip is still loading. The prefetched next clip is kept.
- Medal.tv collection filter (File → Medal Collection, Windows).

### Fixed
- Frame step is now shared with everyone (exact frame); whoever seeks no longer ends up ~0.35 s ahead.
- A clip requested by the host was rejected as "too soon" right after a clip change, stalling the round for 15 s.

### Security
- Peers are untrusted: clip ids/names can't escape the cache folder, sizes and numbers are range-checked, names can't inject HTML into labels, file data is only accepted from the peer it was requested from, connection codes can't be zip bombs, message floods are dropped, and the clip cache is size-limited.

## [4.6.0] - 2026-04-16

### Added
- **Desync-Heartbeat:** RTT-compensated position sync every 5s corrects drift between host and guests.
- **Shared Pool Robustness:** Clip-count tracking, 10s timeout with 3-retry fallback, pool exhaustion detection, and `uploaded_by` fix for remote clip flag.
- **Session State Consolidation:** Replaced scattered boolean flags with `SessionPhase` enum and `PrefetchState` enum for clearer workflow tracking.
- **Resumable Chunked Uploads:** 5 MB chunked upload with resume support via `GET /status`. Old single-POST upload preserved for backward compatibility.
- **Auto-Updater:** GitHub release check on startup with download + in-place EXE swap (Windows). Supports "Skip this version" and "Later" options.
- **Prefetch Next Video:** Background pre-upload + pre-download of the next clip so transitions are near-instant via cache hits.

### Fixed
- **Server:** Path traversal in upload filenames, WS auth bypass, broadcast dict-view crash, range suffix-byte-range parsing, chunk retransmit false-413, ready-sync re-evaluation on disconnect, zero-byte upload rejection, error message sanitization.
- **Client:** Kicked user auto-reconnect loop, download directory not recreated after cleanup, path traversal in downloads, concurrent download deduplication, reconnect race condition, JSON parse safety.
- **Player:** `_on_video_ready` fallback pausing forever, `closeEvent` not disconnecting session, `_skip` not syncing in session mode, stale `_operation_status`, prefetch phase gating, `_host_wait_for_ready` transition, `_on_all_ready` video_id validation.
- **Types:** Resolved all Pyright type-checker errors (Optional narrowing, parentWidget null, MPV property isinstance guards).

### Removed
- One-time migration scripts (`migrate_pyside6.py`, `migrate_vlc.py`).
- Stale documentation (`implementation_plan.md`, `mpv_dll_usage.md`).
- Duplicate TODO file (`todo2.md`, merged into `TODO.md`).

## [4.5.0] - 2026-02-20

### Fixed
- **Server:** Fixed a critical bug where deleting expired rooms blocked the FastAPI event loop, causing the server to freeze for all users. Room deletion is now handled asynchronously.
- **Server:** Fixed a memory leak in the rate limiting system where old IP addresses were never pruned from the `join_attempts` dictionary.
- **Server:** Fixed an issue where partial video uploads from dropped connections were left on disk until room expiration. Incomplete files are now immediately deleted.
- **Client:** Fixed a resource leak where temporary downloaded video files were never deleted, eventually exhausting the user's `%TEMP%` drive. The client now cleans up its temporary directory on disconnect and application exit.
- **Client:** Optimized configuration saving to prevent excessive disk I/O when rapidly changing settings (e.g., dragging the volume slider). Settings are now debounced with a 300ms timer.

### Improved
- **Code Quality:** Resolved all Pylance/type-checker errors across the codebase.
  - Added null-safety guards for Optional returns (`menuBar()`, `centralWidget()`, `clipboard()`, VLC instance).
  - Migrated core playback engine from `python-vlc` to `python-mpv` (`libmpv`) for better performance and stability without a system-wide installation requirement.
  - Fixed `SessionClient` possibly-unbound errors from conditional import.
  - Fixed argument type mismatches (`config.get()` returning Optional passed to typed parameters).
  - Fixed `DraggableButtonBar.layout` shadowing `QWidget.layout()` (renamed to `_layout`).
  - Added `pyrightconfig.json` for PyQt5 stub false-positive suppression.
