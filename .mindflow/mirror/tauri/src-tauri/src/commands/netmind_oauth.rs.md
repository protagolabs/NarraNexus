---
code_file: tauri/src-tauri/src/commands/netmind_oauth.rs
last_verified: 2026-12-22
stub: false
---

## 2026-12-22 — Power authentication

The open, take and cancel commands use a per-attempt identifier. The native window label and both navigation callbacks capture that identifier. A callback delivers only into its own slot and closes its own window. Polling consumes the result once. Cancellation and build failures discard the slot.
