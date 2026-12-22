---
code_file: tauri/src-tauri/src/commands/power_challenge.rs
last_verified: 2026-12-22
stub: false
---

## 2026-12-22 — Native reservation

Allocate generations under the same native lock as the owner, independent of WebView time. Installation returns true only after the single menu is present for the accepted attempt.

## 2026-12-22 — Verification menu ownership

Serialize menu changes on the application main thread. One fixed submenu and two fixed accelerator IDs dispatch through the current owner. A retry reuses any existing menu. Stale operations are ignored and menu failures are logged.

## 2026-12-22 — Verification shortcuts

Attach a temporary Verification submenu to the native application menu. Only the main window can request it. Command+Period cancels the attempt and Command+Shift+Period moves focus back to its cancel button. Removal uses the attempt ID to avoid deleting a newer menu.
