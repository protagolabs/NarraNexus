/**
 * @file_name: channelBoundEvent.ts
 * @description: Tells mounted channel panels that a bind made outside them was saved.
 */
import { useEffect } from 'react';

const CHANNEL_BOUND = 'narranexus:channel-bound';

interface ChannelBound {
  agentId: string;
  channel: string;
}

export function announceChannelBound(bound: ChannelBound): void {
  window.dispatchEvent(new CustomEvent<ChannelBound>(CHANNEL_BOUND, { detail: bound }));
}

/** Run `refresh` when `agentId` gains a binding; pass `channel` to hear about that channel only. */
export function useChannelBound(agentId: string, refresh: () => void, channel?: string): void {
  useEffect(() => {
    const onBound = (event: Event) => {
      const { detail } = event as CustomEvent<ChannelBound>;
      if (detail.agentId === agentId && (!channel || detail.channel === channel)) refresh();
    };
    window.addEventListener(CHANNEL_BOUND, onBound);
    return () => window.removeEventListener(CHANNEL_BOUND, onBound);
  }, [agentId, refresh, channel]);
}
