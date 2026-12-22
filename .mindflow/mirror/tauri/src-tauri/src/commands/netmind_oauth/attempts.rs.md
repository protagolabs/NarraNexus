---
code_file: tauri/src-tauri/src/commands/netmind_oauth/attempts.rs
last_verified: 2026-12-22
stub: false
---

## 2026-12-22 — Power authentication

Attempts owns the native result slots under AppState's mutex. The first delivery wins. Cancelled or consumed attempts ignore late delivery. Unit tests cover stale polls and duplicate callbacks.
