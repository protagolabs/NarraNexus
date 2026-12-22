---
code_file: frontend/src/components/awareness/channelBind/useChatChannelBind.ts
last_verified: 2026-12-22
stub: false
---

# useChatChannelBind.ts — runs a bind command typed into the chat

## Why it exists

[[ChatPanel.tsx]] offers every draft to `intercept` before steer and send.
Ordinary chat returns `false` synchronously. For a bind link it returns `true`
and the draft is dealt with here: blocked drafts get a notice, a bind command is
confirmed (agent and host are named) and sent to the owner-checked channel
endpoint. Cancel, refusal and transport errors keep the draft and never fall
through to the model.

## Design decisions

- **Guards are per agent and separate from the composer's submit lock.**
  `busyAgents` covers the whole exchange, dialogs included. `useBindRequests` is
  module-scoped and covers only the request, because the request outlives the
  chat panel (route change) while an open dialog does not. A repeated submit for
  a busy agent is dropped.
- **Dialogs take turns.** `useNotice` holds one dialog and does not settle the
  one it replaces; without the queue, agent A's result would strand agent B's
  confirmation and leave B busy.
- **Success needs a saved Matrix identity** in the response. Then the consumed
  draft of the original agent is dropped if unchanged (`discardChatDraft` in
  [[chatDrafts.ts]]) and mounted channel panels are told
  ([[channelBoundEvent.ts]]).
- Notices never contain the link. A thrown transport error is replaced by a
  generic message because it can include the request.

## Gotchas

If the chat panel unmounts during the request, the bind still completes, clears
the draft and refreshes panels, but its result dialog is not shown.
