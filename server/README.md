# RDM Watch Together — Server

A lightweight signaling + video relay server for the Random Clip Player "Watch Together" feature.

## Quick Start (Docker)

```bash
# 1. Copy and edit the environment config
cp .env.example .env

# 2. Build and run
docker compose up -d

# 3. Check it's running
curl http://localhost:8765/health
```

## Quick Start (Without Docker)

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. (Optional) Set environment variables or use defaults
export RDM_PORT=8765
export RDM_ACCESS_KEY=$(openssl rand -hex 24)   # strongly recommended on a public host

# 3. Run
python server.py
```

## Configuration

All settings are via environment variables (or `.env` file for Docker):

| Variable | Default | Description |
|---|---|---|
| `RDM_HOST` | `0.0.0.0` | Bind address |
| `RDM_PORT` | `8765` | Server port |
| `RDM_UPLOAD_DIR` | `./uploads` | Temp video storage directory |
| `RDM_MAX_FILE_SIZE_MB` | `200` | Max upload size per file (MB) |
| `RDM_MAX_ROOM_STORAGE_MB` | `2000` | Max total storage per room (MB) |
| `RDM_MAX_ROOMS` | `20` | Max concurrent rooms (new rooms get 503 when full) |
| `RDM_ROOM_EXPIRY_SECONDS` | `14400` | Room auto-delete after inactivity (seconds, default 4h) |
| `RDM_ACCESS_KEY` | *(empty)* | Shared secret required to create/join rooms (`X-RDM-Key` header; clients enter it as "Server key"). Empty = open server |
| `RDM_CORS_ORIGINS` | *(empty)* | Comma-separated browser origins for CORS. The desktop client doesn't need CORS |

## Endpoints

| Endpoint | Method | Description |
|---|---|---|
| `/health` | GET | Health check |
| `/rooms` | POST | Create a room |
| `/rooms/{code}/join` | POST | Join a room |
| `/rooms/{code}/upload` | POST | Upload a video clip |
| `/rooms/{code}/videos/{id}?t=<token>` | GET | Stream/download a video (supports range requests; requires the per-user token from create/join) |
| `/ws/{code}` | WS | WebSocket for real-time sync |

## Security

- Room passwords are **bcrypt-hashed** server-side
- **Optional server access key** (`RDM_ACCESS_KEY`) gates room creation and joining — set it on any internet-facing host
- **Per-user stream tokens**: video downloads require a secret token issued at create/join (never broadcast to other users); kicked users' tokens are revoked
- **Rate limiting**: 5 create/join attempts per IP per 60 seconds
- **Resource caps**: room count, per-file size, per-room storage, and chunk size (256 KB–16 MB) are bounded
- **CORS disabled** unless `RDM_CORS_ORIGINS` is set
- Rooms **auto-expire** after the configured inactivity period
- Uploaded files are **cleaned up** when rooms expire

## Architecture

```
Client A                    Server                    Client B
   │                          │                          │
   ├── POST /rooms ──────────►│                          │
   │◄── room_code ────────────┤                          │
   │                          │◄── POST /rooms/join ─────┤
   │                          ├── user_id ──────────────►│
   │── WS /ws/{code} ───────►│◄── WS /ws/{code} ────────┤
   │        (auth)            │        (auth)            │
   │                          │                          │
   │── POST /upload ─────────►│                          │
   │                          ├── video_uploaded ───────►│
   │── play_video ───────────►│                          │
   │                          ├── prepare_video ────────►│
   │                          │◄── GET /videos/{id} ─────┤
   │                          ├── (chunked stream) ─────►│
   │                          │◄── ready ────────────────┤
   │◄── ready_progress ───────┤── ready_progress ───────►│
   │◄── all_ready ────────────┤── all_ready ────────────►│
   │       ▶ play             │         ▶ play           │
   │                          │                          │
   │── play/pause/seek ──────►│                          │
   │                          ├── play/pause/seek ──────►│
```
