# legacy/ — archived code

**Reference only. Nothing here is imported, built or maintained.**
`RandomClipPlayer.spec` excludes it.

## server_mode/ — old server-based Watch Together (archived in 5.0.1)

Watch Together through a self-hosted FastAPI relay. It ran on a Hetzner
server, which is gone. Replaced by the peer-to-peer version (`p2p/`,
`p2p_panel.py`, design in `docs/p2p-watch-together.md`).

| Path | What it was |
|---|---|
| `session_client.py` | Client: WebSocket control + chunked HTTP upload/download |
| `server/` | FastAPI server (rooms, signaling, chunk relay) + Docker setup |
| `player_session_code.py` | Code cut out of `random_clip_player.py`: `SessionPhase`, `TransferOverlay`, `QueueWidget`, `SessionPanel`, the `VideoPlayer` session methods, and the snippets removed from other methods |

`player_session_code.py` is a cut-out, not a working module. To see the code
running in context, check out git tag **`v5.0.0`**, the last version with
both modes wired into the player.
