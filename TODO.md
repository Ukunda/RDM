═══════════════════════════════════════════════
  COMPLETED
═══════════════════════════════════════════════

✅ Keybinds, Frame-skip, Button-bar auto-hide, Favorites filter, Settings menu
✅ Slomo scroll, Drag-to-rearrange buttons, PySide6 migration, MPV integration
✅ Watch Together (rooms, sync, upload/stream, ready-sync, auto-reconnect, kick, etc.)
✅ Fullscreen toggle, scaletempo2 audio filter
✅ Slider seeking fix, Multiskip-Bug fix, Autoplay/Random bug fix
✅ Startup-Dialog, Advanced Info & Status-Overhaul, Transfer Overlay (Stufe 1)
✅ Pool Opt-In/Out pro User, Dislike Dual-Funktion (Blacklist + Trash)
✅ Desync-Heartbeat (RTT-kompensierte 5s Position-Sync)
✅ Shared Pool Robustheit (Clip-Count, Timeout/Retry, Exhaustion, Remote-Clip-Fix)
✅ Session State Consolidation (SessionPhase Enum, PrefetchState)
✅ Resumable Chunked Uploads (5MB Chunks, Resume via GET /status)
✅ Auto-Updater (GitHub Release Check, Download + In-Place Swap)
✅ Prefetch nächstes Video (Background Pre-Upload + Cache-Hit bei Play)

═══════════════════════════════════════════════
  IN PROGRESS — P2P WATCH TOGETHER
═══════════════════════════════════════════════

Ersetzt den server-basierten Watch-Together-Modus (Hetzner-Server ist weg).
Design: docs/p2p-watch-together.md — Branch: feature/p2p-watch-together

✅ Sync-Core (HostAuthority, Intents, ClockSync, Follower, ReadyGate) + Tests
✅ WebRTC-Verbindung per Copy-Paste-Codes (aiortc, STUN), Host-Relay, Streaming
✅ P2P-Panel + Hooks im Player (Ctrl+Shift+T)
✅ Watch-Kopien: große Clips vor dem Senden auf 1080p HEVC verkleinern
   (PyAV, GPU-Encoder, kein ffmpeg-Download nötig), abschaltbar im Panel
✅ Drag & Drop eines Clips ins P2P-Panel (ersetzt den laufenden Clip, auch während er lädt)
✅ Prefetch: nächster Clip lädt im Hintergrund, Drag & Drop gewinnt immer
✅ Sync-Bugs: Frame-Step wird geteilt, Seek ohne 0,35-s-Versatz
✅ Härtung gegen böswillige Peers (Pfade, Zahlen, Namen, Codes, Flooding, Speicher)

🔲🔴 PyInstaller-EXE mit aiortc/PyAV bauen und testen (Spec ist angepasst, ungetestet)
🔲🟡 Alle pausieren, wenn jemand hängt (z. B. Seek hinter den Download)

🔲🔴 Committen + mergen (p2p/, p2p_panel.py, tests/, docs/ sind noch untracked)
🔲🔴 Mit echten Leuten über das Internet testen (verschiedene Router/Netze)
🔲🟡 TURN-Server-Einstellungen im Settings-Dialog (Config-Key "p2p":
   turn_url/turn_user/turn_pass wird schon gelesen, aber kein UI).
   Nötig für CGNAT/DS-Lite/Mobilfunk.
🔲🟡 Wiederverbinden nach Verbindungsabbruch (Host-Abgang beendet die Runde)
🔲🟢 Alten Server-Modus entfernen (session_client.py, server/, SessionPhase,
   _ignore_remote), sobald P2P sich bewährt hat
🔲🟢 scripts/_p2p_patch_player.py löschen (einmaliges Patch-Skript)

═══════════════════════════════════════════════
  OPEN — FEATURES
═══════════════════════════════════════════════

🔲🔴 Video-Queue mit sichtbarem Queue-Widget
   Im Session-Panel eine sichtbare Video-Queue anzeigen. Drag-to-reorder.
   Server: Queue pro Room (add, remove, reorder, peek_next).
   Client: Queue-Widget, Background-Download, Prefetch-Cache (max 2 Videos).
   Abhängigkeit: Profitiert von State Machine für saubere Transitions.

🔲🔴 Transfer-Optimierung (Stufe 2+3)
   Parallele Chunk-Downloads, Kompression für Signaling, konfigurierbare
   Dateigrößen-Warnung (>500 MB → Bestätigungsdialog).
   (P2P-Transfer per WebRTC ist jetzt Teil von P2P Watch Together, s. oben.)

═══════════════════════════════════════════════
  OPEN — HOUSEKEEPING
═══════════════════════════════════════════════

🔲🟡 Modul-Split (random_clip_player.py → config, widgets, session_panel, player, main)
   Vorgeschlagene Aufteilung:
   - config.py: ConfigManager + COLORS + Defaults (~200 LOC)
   - widgets.py: StyledButton, ClickableSlider, ButtonBar, Dialoge, Overlay (~800 LOC)
   - session_panel.py: SessionPanel (~500 LOC)
   - player.py: VideoPlayer (~2000 LOC)
   - main.py: Entry-Point, Argument-Parsing, Logging (~50 LOC)
   Timing: Nach Feature-Freeze.

🔲🟢 (Legacy, entfällt mit P2P) Server: Room-Count-Limit (max 50 Rooms)
   Einzeiler in create_room. if len(rooms) >= MAX_ROOMS: return 503.

🔲🟡 (Legacy, entfällt mit P2P) Server: Auth-Token statt user_id
   Bei Join: Server generiert JWT/HMAC-Token, Client sendet Token bei WS-Auth.
   Verhindert user_id-Spoofing. Niedrige Priorität (Server läuft lokal/Docker).

🔲🟢 Folder-Scan: rglob("*") → gezielte Extension-Globs (*.mp4, *.mkv, etc.)
   Nur messbar bei Verzeichnissen mit vielen Nicht-Video-Dateien.
