---
code_file: frontend/src/components/awareness/channelBind/channelBoundEvent.ts
last_verified: 2026-12-22
stub: false
---

# channelBoundEvent.ts — "a binding was saved" for mounted channel panels

## Why it exists

The channel list and the channel card keep their own query results. A bind made
in the chat composer is saved outside both, so they would keep showing "not
bound" and offer Bind again. `announceChannelBound` / `useChannelBound` connect
them over a `narranexus:*` window event, the mechanism the app already uses
between unrelated components.

## Design decisions

- The event carries only `agentId` and `channel`, never credential data.
  Listeners refetch through their own fetch path.
- `useChannelBound` ignores other agents, so a late bind for A does nothing in
  B's panel.

## Upstream / Downstream

Sent by [[useChatChannelBind.ts]] after the backend confirmed the saved
credential. Heard by [[IMChannelsSection.tsx]] and [[NarramessengerConfig.tsx]].
