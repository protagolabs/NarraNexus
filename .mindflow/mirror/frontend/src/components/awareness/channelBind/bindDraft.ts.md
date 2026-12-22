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
- **The URL is judged as pasted.** Sentence punctuation after it and marks that
  wrap it in pairs (`*x*`, `__x__`, `(x)`) are outside the URL. An unmatched
  closing mark is a legal path character, so it stays and fails the path check;
  a `*`, `_` or `~` that opens and never closes is refused. Text that merely
  follows a URL without a delimiter (`…md(old)`, `…mdhttps://…`) is part of it.
- **No repair.** A URL that `new URL` had to rewrite (userinfo, port, dot
  segments) is refused. Only `http` → `https`, host case, and dropping the
  query/fragment are normalised.
- **`notAlone`** covers a second link, pending attachments, and any draft that is
  not, as a whole, one of the anchored `BIND_COMMAND` templates (the link alone,
  NarraMessenger's own sentence, brief commands in English and Chinese such as
  "bind this LINK" or "please help me bind LINK"). Optional words are spelled out
  inside each template, so one command matches and a second one does not.
  A successful bind clears the whole draft, so everything in it has to be
  accounted for; matching word by word cannot tell a second instruction from the
  command. Add a template, never a word filter.
- **No regex lookbehind.** The desktop app runs on the system WebKit from macOS
  12.0, which throws on one, and a regex at module scope would take the chat
  chunk down with it. `eslint.config.js` refuses it in shipped sources, and
  `src/__tests__/no-regex-lookbehind.test.ts` makes that fail CI.
- A guide URL without a token segment, or on another host, is ordinary chat.

## Gotchas

The backend's `_parse_bind_command` ([[_narramessenger_service.py]]) reads the
same link forms. `tests/narramessenger_module/bind_link_cases.json` runs in both
suites; add new URL forms there. The backend also accepts bare tokens and other
hosts, which are not chat commands here.
