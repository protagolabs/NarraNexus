/**
 * @file_name: channelBoundEvent.test.tsx
 * @description: An open channel list and NarraMessenger card pick up a bind made elsewhere.
 */
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { IMChannelsSection } from '../../IMChannelsSection';
import { NarramessengerConfig } from '../../NarramessengerConfig';
import { builtinChannelsReady } from '../../registerBuiltinChannels';
import { announceChannelBound } from '../channelBoundEvent';

const credential = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api', () => ({
  api: {
    channelCredential: credential,
    pluginChannels: async () => ({
      success: true,
      data: [{
        name: 'narramessenger',
        display_name: 'NarraMessenger',
        owner: 'builtin.channels.narramessenger',
        ui: { label: 'NarraMessenger', icon: 'bot', order: 10 },
      }],
    }),
  },
}));

vi.mock('@/stores', () => ({ useConfigStore: () => ({ agentId: 'agent_a' }) }));

const UNBOUND = { success: true, data: null };
const BOUND = {
  success: true,
  data: { enabled: true, matrix_user_id: '@a:example.org', connection_mode: 'matrix' },
};
const announce = (agentId: string, channel = 'narramessenger') =>
  act(async () => announceChannelBound({ agentId, channel }));

describe('channel panels and a bind made elsewhere', () => {
  beforeEach(() => credential.mockReset().mockResolvedValue(UNBOUND));

  it('refreshes the badge and the open card', async () => {
    await builtinChannelsReady;
    render(<IMChannelsSection />);
    fireEvent.click(await screen.findByRole('button', { name: /NarraMessenger/ }));
    await screen.findByLabelText('Bind command');
    credential.mockResolvedValue(BOUND);
    await announce('agent_a');
    expect(await screen.findByText('@a:example.org')).toBeInTheDocument();
    expect(screen.getByText('1/1 connected')).toBeInTheDocument();
  });

  it("ignores another agent's bind", async () => {
    await builtinChannelsReady;
    render(<IMChannelsSection />);
    await waitFor(() => expect(credential).toHaveBeenCalledTimes(1));
    await announce('agent_b');
    expect(credential).toHaveBeenCalledTimes(1);
  });

  it("the card ignores another channel's bind", async () => {
    render(<NarramessengerConfig />);
    await waitFor(() => expect(credential).toHaveBeenCalledTimes(1));
    await announce('agent_a', 'slack');
    expect(credential).toHaveBeenCalledTimes(1);
  });

  it('keeps half-typed input when the refresh still finds no binding', async () => {
    render(<NarramessengerConfig />);
    fireEvent.change(await screen.findByLabelText('Bind command'), { target: { value: 'half' } });
    await announce('agent_a');
    expect(credential).toHaveBeenCalledTimes(2);
    expect(screen.getByLabelText('Bind command')).toHaveValue('half');
  });

  it('a read that began before the bind cannot undo it', async () => {
    let answerOldRead!: (response: unknown) => void;
    credential.mockReturnValueOnce(new Promise((resolve) => { answerOldRead = resolve; }));
    credential.mockResolvedValue(BOUND);
    render(<NarramessengerConfig />);
    await announce('agent_a');
    expect(await screen.findByText('@a:example.org')).toBeInTheDocument();
    await act(async () => answerOldRead(UNBOUND));
    expect(screen.getByText('@a:example.org')).toBeInTheDocument();
  });
});
