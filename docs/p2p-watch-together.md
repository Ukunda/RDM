# Watch Together (P2P) — Design

Status: implemented (v5.0.0) on branch `feature/p2p-watch-together`, not yet merged.
Replaces the server-based Watch Together, which needed a hosted relay (the
Hetzner box, now gone). That code is archived in `legacy/server_mode/` since
5.0.1 (not built).

## Why

The old system routed everything through a FastAPI server: chunked uploads,
a WebSocket for control, and a 5 s heartbeat to fix drift. It needed a server
we pay for and keep running, and the sync was fragile: echo loops
(`_ignore_remote`), toggles that crossed each other, and seeks during
buffering that made drift worse.

The rework has two goals:

1. **No server to host.** Peers connect directly over WebRTC.
2. **Stable sync by design.** One authority, absolute state, a shared clock,
   and corrections that never fight each other.

## Overview

```
          ┌──────────── host ────────────┐
          │ HostAuthority  (state)       │
          │ ReadyGate      (clip start)  │
          │ ClipStore      (files/relay) │
          └──┬───────────────┬───────────┘
   WebRTC    │               │    WebRTC
 control+file│               │control+file
          ┌──┴──┐         ┌──┴──┐
          │guest│         │guest│     (star topology, no guest↔guest links)
          └─────┘         └─────┘
```

- **Topology: star.** Every guest has one WebRTC connection to the host.
  The host is the only authority for playback state and for which clip is
  current.
- **Signaling: copy-paste codes, no server.** See [Connecting](#connecting).
- **NAT traversal:** Google public STUN by default. An optional TURN server
  can be set in config (see [Limits](#limits-and-open-points)).

## Modules

| File | Role | Qt? |
|---|---|---|
| `p2p/codes.py` | Encode/decode `RCP1-…` connection codes (SDP → slimmed → zlib → base64url) | no |
| `p2p/peer.py` | `LoopThread` (one asyncio loop in a daemon thread), `PeerLink` (one `RTCPeerConnection` with two data channels), ICE config | no |
| `p2p/sync_core.py` | Pure sync logic: `ClockSync`, `PlaybackState`, `Intent`, `HostAuthority`, `Follower`, `ReadyGate` | no |
| `p2p/clips.py` | Quick clip IDs, MP4 probing, `ClipStore` of (possibly still growing) files | no |
| `p2p/watchcopy.py` | Shrinks big clips before sharing (PyAV, HEVC on the GPU) | no |
| `p2p/session.py` | `P2PSession`: host/guest protocol, clip rotation, file serving/relay | no |
| `p2p_panel.py` | `P2PController` (drives mpv from the shared state) and `P2PPanel` (sidebar UI) | yes |
| `random_clip_player.py` | Hooks: menu entry (Ctrl+T), input handlers forward to the controller while `_p2p_active()` | yes |

Everything below `p2p_panel.py` is Qt-free and unit-testable.

## Threading

- All of `p2p/session.py` runs on the `LoopThread` (asyncio + aiortc).
  Its public methods may be called from any thread and return
  `concurrent.futures.Future`.
- Events come back through `SessionEvents` callbacks on the loop thread.
  `p2p_panel._Events` re-emits them as Qt signals (`_Bridge`), so they land on
  the main thread. Same rule as the rest of the app: never touch widgets from
  the loop thread.
- File reads for serving run in the default executor (`run_in_executor`).

## Connecting

aiortc gathers all ICE candidates before `localDescription` is ready, so one
code per direction is enough (no trickle ICE):

1. Host clicks **Runde eröffnen**, then **Jemanden einladen** → gets an
   *offer code* (contains an invite id). Sends it to the guest via any chat.
2. Guest pastes it, clicks **Beitreten** → gets an *answer code*, sends it back.
3. Host pastes the answer → link opens. Guest sends `hello`, host replies
   `welcome` (user list, current state, current clip).

One invite = one guest. Codes tolerate line breaks and backticks from chat apps.
SDP lines not needed for data channels (`extmap`, `rtpmap`, …) are dropped to
keep codes short.

Each `PeerLink` has two **pre-negotiated** data channels (fixed ids, so no
extra signaling round):

- `control` (id 0): JSON messages, ordered, reliable.
- `file` (id 1): binary clip data, ordered, reliable, with backpressure
  (pause above 1 MB buffered, resume below 256 KB).

## Sync model

### State, not commands

The host owns one `PlaybackState`:

```
version, clip_id, playing, position, speed, anchor, by, action
```

`position` is valid at host time `anchor`. Anyone can compute the position
*now*: `position + (host_now - anchor) * speed` (if playing). The host
broadcasts the full state on every change and again every 1 s.

### Intents

Nobody changes playback directly — not even the host's own UI. Everyone sends
an `Intent` (`play`, `pause`, `seek`, `speed`), always **absolute** (never a
toggle), tagged with the state version the sender was looking at.

`HostAuthority.apply` rules:

- Applied strictly in arrival order (one host = one order).
- `play`/`pause` are idempotent: two people pressing pause → one change.
- Stale sender (`base_version` < current): its position is ignored for
  play/pause, the host's current position is used, so nobody jumps back.
- Pause position from the sender is used only if within 2 s of the host's.
- `seek` always uses the requested position.
- `play` is scheduled `START_DELAY` (0.35 s) in the future, so everyone
  starts together.
- `seek` is anchored *now*: whoever seeked already jumped locally, and the
  others land on the right spot because the Follower computes the position at
  host time (they arrive one network delay later, ~20–50 ms).
- While a new clip is loading (gate closed), play/pause/seek are ignored.

Applying a received state never sends a message, so echo loops can't happen
(replaces `_ignore_remote`).

### Shared clock

Guests ping the host (every 0.5 s for the first 8, then every 5 s).
`ClockSync` estimates `host_time - local_time` NTP-style: the median offset
of (up to 5) samples whose RTT is within 1.5x + 5 ms of the lowest RTT, out of
the last 20 — this filters out samples delayed by a busy file channel.

### Follower (local correction)

`P2PController` ticks every 250 ms and asks `Follower.tick` for a
`Correction` (pause / seek / speed):

| Situation | Action |
|---|---|
| State paused, or play scheduled but not started | pause, seek to target if off by > 0.05 s; a *new* paused `seek` state (frame step) is applied exactly even if smaller |
| Should play but mpv paused | unpause, seek if needed |
| Buffering (`paused_for_cache`) | **never seek** — only restore speed |
| Drift > 1.0 s | one hard seek |
| Drift > 0.08 s | nudge speed ±5 % until drift < 0.03 s |
| Otherwise | run at state speed |

Local user actions are optimistic for pause and seek: mpv reacts immediately
and the Follower holds off for 1 s (`LOCAL_HOLD`) until the host's new state
arrives. Play is *not* optimistic — it waits for the scheduled start.

While P2P is active, the slow-motion button doesn't set mpv speed directly
(the Follower owns speed, including nudges); it sends a `speed` intent.

Frame step (`_frame_step_forward/backward`): mpv steps locally, then 150 ms
later the controller sends the exact new position — a `pause` intent if the
state was playing, else a `seek` — so everyone shows the same frame.

## Clips

### Who picks the next clip

There's no shared pool on a server. Clips come from the **contributors'**
own libraries in **round-robin**. Contributors are the host, plus — if the
host allows guest clips — every guest who opted in to share theirs (see Room
settings).

1. Anyone presses **Nächster Clip** (or autoplay fires at the host's EOF) →
   `next` to host. If a next clip is already reserved (see Prefetch), it
   starts right away and steps 2–4 are skipped.
2. Host asks the next contributor in rotation (`provide_clip`).
3. That client takes the next file from its own shuffled queue
   (`VideoPlayer.p2p_pick_next_clip`; reshuffled when used up, like solo
   mode) and shares it, or answers `no_clip` (empty or missing folder).
4. No answer within 15 s, or `no_clip` → host asks the next person.
   Nobody has clips → notice "Mischt eure Listen neu".

An *unrequested* clip (drag & drop) within 2 s of the last clip change is
rejected with a notice (spam guard). Answers to the host's own requests are
never rejected. "Previous clip" is disabled in a session.

### Room settings

Settings of the whole round live on the host (`P2PSession.room`), are sent
in `welcome` and as `room` whenever they change; the player shows them, never
the other way round:

| Setting | Who may change it | Meaning |
|---|---|---|
| `autoplay` | anyone (Auto button / A key, `set_room`) | At the end of a clip the host requests the next one. The Auto button shows the round's value; leaving the round restores your own. |
| `guest_clips` | host only (checkbox "Auch Clips der Gäste verwenden", config `p2p.guest_clips`, default on) | Off: the rotation only uses the host's clips. |

Per guest, **opt-in**: "Meine Clips in die Runde geben" (config
`p2p.share_clips`, default **off**). Sent in `hello` and as `share` when
toggled; the host marks sharing guests in the user list. A guest who doesn't
share is never asked for a clip. If the asked guest stops sharing (or the
host turns guest clips off), the host asks the next contributor at once.
Drag & drop is not affected: anyone can always show a clip that way.

### Clip identity and transfer

- `quick_clip_id`: SHA-256 of size + first and last 1 MB (not the whole file),
  so big clips are shared instantly. Integrity comes from the reliable ordered
  channel plus a size check.
- Transfer is pull-based: receiver sends `file_request(clip_id, offset)`,
  sender streams 64 KB chunks with a binary header `(kind, clip_id, offset)`.
- **Relay:** a guest's clip goes guest → host → other guests. The host
  forwards bytes as they arrive (`ClipStore.wait_for`), not after the upload
  finishes.
- **Cache/resume:** received clips go to `<config dir>/p2p_cache/<clip_id><ext>`.
  A `.part` file is resumed from its size; a complete file of the right size is
  a cache hit (no transfer).

### Watch copies (shrinking big clips)

The real bottleneck is transfer speed, not sync. aiortc's data channel is
pure Python: **~5.7 MB/s (≈46 Mbit/s) on loopback** (measured on an
i9-13900K), and the host shares that among everyone it serves. A 500 MB,
90 s Medal clip is ~45 Mbit/s, so it can't stream to 2–3 guests at once.

So before a clip is shared, `P2PController._prepare_and_share` (worker
thread) checks it and, if it's worth it, re-encodes a **watch copy**:

- **When:** file ≥ 30 MB and (bitrate > 16 Mbit/s, or not streamable, or
  duration unknown). Smaller/low-bitrate files go out as they are.
- **How:** PyAV (already installed with aiortc; its FFmpeg build includes
  NVENC/QuickSync/AMF and libx264), so **nothing to download or bundle**.
  Max 1080p, `+faststart` MP4, AAC audio is copied as is (else re-encoded).
- **Encoder order** (first one that opens on this PC, probed once):
  `hevc_nvenc` → `hevc_qsv` → `hevc_amf` (~6 Mbit/s) → `h264_nvenc` →
  `h264_qsv` → `h264_amf` (~10 Mbit/s) → `libx264` (CPU). CPU HEVC is left
  out (too slow). HEVC is ~30–50 % smaller than H.264 at the same quality,
  and every peer plays through mpv, so decode support isn't a concern.
- **Cache:** `p2p_cache/watch/<quick id of original>.mp4`; a clip shared
  twice is encoded once.
- The owner's original is never touched; once the clip plays,
  `current_video` points at the original (like/block/move still work).
  Everyone, owner included, plays the same watch copy, so timestamps match
  exactly.
- While encoding a clip the host asked for, the contributor sends
  `preparing`; the host then waits up to 300 s instead of 15 s.
- A newer share of the same kind cancels an encode still running: a drop
  replaces an earlier drop, but never the clip being prepared as *next*.
- The watch-copy folder is capped at 3 GB (oldest first).
- If encoding fails, the original is sent.
- Panel checkbox **"Große Clips verkleinern"** (config `p2p.watch_copy`,
  default on).

Measured on a 30 s, 1440p60, 179 MB synthetic clip (RTX 4090 / i9-13900K):

| Encoder | Time | Size |
|---|---|---|
| hevc_nvenc | 4.8 s (6.2× real time) | 33 MB |
| hevc_qsv | 8.7 s | 24 MB |
| h264_nvenc | 4.3 s | 52 MB |
| h264_qsv | 5.2 s | 42 MB |
| libx264 | 13.4 s | 47 MB |

### Drag & drop

Dropping a video file on the P2P panel shares it right away, replacing the
current clip — also while that one is still loading (goes through the same
watch-copy step). The reserved next clip stays next.

### Streaming and the ReadyGate

`probe_media` checks if a file can play before it's complete:

- MP4/MOV: streamable only if `moov` comes before `mdat` (faststart);
  duration from `mvhd`.
- MKV/WebM: streamable, duration unknown → must download fully.
- Anything else: must download fully.

A partial file plays via mpv's `appending://` protocol once 5 s worth of
average bitrate is on disk.

The host's `ReadyGate` decides when a new clip starts. A peer is ready if it
has the whole file, or the file is streamable and:

- it has ≥ 5 s prebuffered, and
- it downloads ≥ 1.2× the bitrate, **or** the remaining download finishes
  at least 5 s before playback would catch up.

When everyone is ready, the host starts the clip for all at
`now + START_DELAY`. The panel shows per-person progress and ETA. Peers with
no progress for 10 s are reported as stalled, and the host can press
**Nicht länger warten** to start without them.

## Prefetching the next clip

While a clip plays, the next one is already transferred, so pressing Next
starts it almost at once. Players can interrupt at any time by dragging in a
clip, so the prefetched clip is only a **reservation**, never a commitment.
The panel shows it as "Als Nächstes: …".

**Flow**
1. Once the current clip has started for everyone, the host asks the next
   contributor in the rotation for a clip (`provide_clip` with
   `prefetch: true`). It shrinks it if needed and offers it
   (`clip_offer` with `prefetch: true`).
2. The host broadcasts it (`next_clip`). Peers download it in the
   background once they have the current clip.
3. Next / autoplay at EOF: the `next` clip becomes current immediately
   (mostly on disk already, so the ReadyGate opens fast), and the host
   prefetches the one after.
4. Next pressed while the next clip is still being prepared: it starts as
   soon as it arrives. If the preparer has nothing or times out, the host
   asks for a clip right away instead.

**Safety rules**
- **Drag & drop always wins.** A dropped clip replaces the current one
  immediately, even while the current one is still loading. Transfers of
  clips that are neither current nor next are cancelled (`_prune_serves`);
  partial files stay in the cache for resume. The reserved next clip stays
  next. If the dropped clip *is* the next clip, it's simply promoted.
- **Current clip first.** Senders pause a next-clip transfer while a
  current-clip transfer to the same peer runs; receivers request the next
  clip only once they have the whole current clip.
- **One reservation at a time.** Unsolicited prefetch offers (nobody asked
  this peer) are ignored.
- **Invalidation:** the reservation is dropped and a new one requested if
  its owner leaves before the host has the whole file, or if the owner's file
  disappears (blocked/moved/deleted during the session — the owner reports
  `clip_gone` after 1 s of failed reads). Same for the *current* clip while
  it's still loading: the host skips to the next one.
- **Drop spam:** each user has at most one drop being prepared (a newer one
  cancels the older encode); the host keeps the 2 s cooldown for
  unrequested clips.
- **Disk:** received clips are capped at 5 GB (oldest first, never the
  current or next clip, never anything but `<clip id>.<ext>` files), and a
  clip is only fetched if ≥ 1 GB stays free.

## Protocol messages (control channel)

| Type | Direction | Payload |
|---|---|---|
| `hello` | guest → host | `user_id`, `name`, `share` (opt-in) |
| `welcome` | host → guest | `host_id`, `you` (id the host assigned), `users`, `room`, `state`, `clip`, `next` |
| `users` | host → all | user list (`id`, `name`, `host`, `share`) |
| `room` | host → all | `autoplay`, `guest_clips`, `by` (who changed it) |
| `set_room` | guest → host | `autoplay` (a guest's `guest_clips` is ignored) |
| `share` | guest → host | `on`: guest opts in/out of sharing its clips |
| `ping` / `pong` | guest ↔ host | `t0` / `t0`, `th` |
| `intent` | guest → host | `kind`, `base_version`, `position`, `speed` |
| `state` | host → all | full `PlaybackState` |
| `clip_offer` | guest → host | `ClipMeta`, `prefetch` |
| `clip` | host → all | `ClipMeta` of the new current clip |
| `next_clip` | host → all | `ClipMeta` of the reserved next clip, or `null` |
| `clip_gone` | guest → host | `clip_id`: the owner can't read its file anymore |
| `file_request` | any → source | `clip_id`, `offset` |
| `progress` | guest → host: own progress; host → all: gate snapshot | |
| `next` | guest → host | |
| `no_clip` | guest → host | `prefetch` |
| `preparing` | guest → host | `prefetch`; asked contributor is making a watch copy; host waits up to 300 s |
| `provide_clip` | host → guest | `prefetch` |
| `notice` | host → guest | `text` (optional `rejected` clip id) |

## Security (untrusted peers)

Anyone with a code is a peer, and a peer can send anything. So:

- **Clip metadata** (`ClipMeta.from_msg`): `clip_id` must be 32 lowercase hex
  (it becomes a file name — this blocks path traversal), size 1 B–8 GiB,
  finite duration < 24 h; the name is reduced to a plain file name
  (`safe_name`), and the cache file's extension must be a known video
  extension (else `.bin`).
- **Numbers** in intents and states: finite, position 0–24 h, speed 0.1–4×;
  anything else is dropped (no NaN/inf can reach mpv or the clock).
- **Names** (users, owners, `by`): no control characters, no `<`/`>` (Qt
  labels render HTML), max 40 chars; panel labels are plain text.
- **Identity:** the host assigns the id; a `hello` claiming an id already in
  use gets a fresh one (`welcome.you`). One `hello` per link.
- **File data** is only accepted from the link we requested that clip from,
  only at the expected offset, and never past the declared size.
- **File requests** are served only for the current or next clip, only from
  bytes we have, and never back to the peer we're receiving it from.
- **Disk:** see Prefetch (5 GB cache cap, 1 GB free reserve, 3 GB watch
  copies).
- **Codes:** max 20 000 chars, decompressed max 64 KB (no zip bombs), fields
  type-checked.
- **Flooding:** > 100 control messages/s or a message > 64 KB from one peer
  is dropped; max 8 guests per host.
- **Not covered:** received clips are decoded by mpv/FFmpeg, so a crafted
  video could target a decoder bug (same as opening any downloaded video).
  Only clips you share yourself are re-encoded. Data channels are encrypted
  (DTLS); the codes carry the fingerprints, so an attacker would have to
  tamper with the codes in your chat.

## Tests

```bash
pip install pytest
python -m pytest tests -q
```

- `tests/test_sync_core.py` — the desync cases from the old design
  (crossed toggles, stale positions, drift, ready-gate math).
- `tests/test_p2p_session.py` — host + 2 guests over real WebRTC on loopback.
- `tests/test_p2p_panel_smoke.py` — two controllers + panels with a fake mpv,
  offscreen Qt (incl. a drag & drop replacing the playing clip).
- `tests/test_watchcopy.py` — watch copy size/scale/reuse/cancel (MP4 + MKV),
  host waiting while a clip is prepared.
- `tests/test_prefetch_and_safety.py` — prefetch and promotion, drop keeps
  next, drop while loading, owner's file gone, Next while next is prepared,
  and the validation rules above.
- `tests/test_room_settings.py` — shared autoplay, host "only my clips",
  guest opt-in/out, guests can't change `guest_clips`, late joiners get the
  room.

## Limits and open points

- **Strict NAT / CGNAT / DS-Lite:** STUN alone can't connect two peers behind
  symmetric NATs. That needs a TURN relay. `P2PSession` already accepts one,
  read from config key `p2p` (`turn_url`, `turn_user`, `turn_pass`), but there's
  no UI for it and no default server.
- **Host leaving ends the session.** Guests get "Verbindung zum Host verloren";
  there's no host migration or reconnect.
- **Host upload is the bottleneck.** Every byte to every guest goes through the
  host's upload (star topology), and aiortc tops out around 5–6 MB/s per
  process. Watch copies and prefetching work around this; a chain relay
  (owner → A → B → C) would be the next step.
- **Seeking past the downloaded part** makes that viewer wait. Planned:
  pause everyone while someone is stalled (like Syncplay).
- A drop within 2 s of the last clip change is rejected (spam guard); the
  user has to drop again.
- **One invite code per guest**, exchanged by hand.
- UI strings in the P2P panel are German only.
