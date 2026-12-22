---
code_file: frontend/src/components/awareness/channelBind/bindDraft.ts
last_verified: 2026-12-22
stub: false
---

# bindDraft.ts — is this chat draft a bind command?

## Why it exists

A NarraMessenger bind link carries a one-time credential. If it reaches a model
turn or a steer message, the token is in the transcript and the model may spend
it. This pure classifier decides before anything is sent: `none` (ordinary
chat), `bind` (exactly one command) or `blocked` with a reason.

## Design decisions

- **Broad detection, strict validation.** Detection looks for an official host
  followed by `/<something>/setup-guide`, with or without a scheme, after undoing
  width variants, invisible characters, Markdown escapes and percent-encoding.
  Validation takes the whole URL and accepts only the two exact paths on the two
  official hosts. Whatever falls between the two is `unrecognized`.
- **No repair.** A URL that `new URL` had to rewrite (userinfo, port, dot
  segments) is refused. Only `http` → `https`, host case, and dropping the
  query/fragment are normalised.
- **`notAlone`** covers a second link, pending attachments, and any wording left
  after removing the link and a short vocabulary (NarraMessenger's own sentence,
  "bind this" in English or Chinese). Unknown wording is blocked because
  blocking is the safe side; keep the vocabulary short and free of negations.
- A guide URL without a token segment, or on another host, is ordinary chat.

## Gotchas

The backend's `_parse_bind_command` ([[_narramessenger_service.py]]) reads the
same link forms. `tests/narramessenger_module/bind_link_cases.json` runs in both
suites; add new URL forms there. The backend also accepts bare tokens and other
hosts, which are not chat commands here.
