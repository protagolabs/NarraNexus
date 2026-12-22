/**
 * Bind links typed into the chat composer: they go to the channel API or
 * nowhere, never to run()/steer(), and a slow bind belongs to the agent it was
 * submitted for.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

const h = vi.hoisted(() => ({
  steer: vi.fn(() => true),
  run: vi.fn(),
  bind: vi.fn(),
  upload: vi.fn(),
  credential: vi.fn(),
  isLoading: false,
}));

vi.mock('@/hooks', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks')>();
  return {
    ...actual,
    useAgentWebSocket: () => ({ run: h.run, reconnect: vi.fn(), stop: vi.fn(), steer: h.steer, isLoading: h.isLoading }),
    useFastMode: () => [false, vi.fn()],
  };
});

vi.mock('@/lib/api', () => ({
  api: {
    getSimpleChatHistory: vi.fn().mockResolvedValue({ success: true, messages: [], total_count: 0 }),
    getTranscriptionAvailability: vi.fn().mockResolvedValue({ available: false, reason: '' }),
    channelBind: h.bind,
    channelCredential: h.credential,
    pluginChannels: async () => ({
      success: true,
      data: [{
        name: 'narramessenger',
        display_name: 'NarraMessenger',
        owner: 'builtin.channels.narramessenger',
        ui: { label: 'NarraMessenger', icon: 'bot', order: 10 },
      }],
    }),
    uploadAttachment: h.upload,
  },
}));

import { IMChannelsSection } from '@/components/awareness/IMChannelsSection';
import { builtinChannelsReady } from '@/components/awareness/registerBuiltinChannels';
import { getChatDraft } from '@/lib/chatDrafts';
import { useChatStore, useConfigStore } from '@/stores';
import { ChatPanel } from '../ChatPanel';

const A = 'a1';
const B = 'b1';
const TOKEN = 'AbCd12';
const LINK = `https://api.netmind.chat/${TOKEN}/setup-guide.md`;
const PENDING = 'Loading channel…';
const BOUND = { success: true, data: { matrix_user_id: '@test:example.org' } };

function selectAgent(agentId: string) {
  act(() => {
    useConfigStore.setState({ agentId });
    useChatStore.setState({ activeAgentId: agentId });
  });
}

function switchTab(label: string) {
  fireEvent.click(screen.getAllByRole('button', { name: label })[0]);
}

const composer = () => screen.getByPlaceholderText<HTMLTextAreaElement>(/^(Type a message|Add to this run)/);

function submit(text: string) {
  fireEvent.change(composer(), { target: { value: text } });
  fireEvent.keyDown(composer(), { key: 'Enter' });
}

const confirmBind = async () => fireEvent.click(await screen.findByRole('button', { name: 'Bind' }));
const dismiss = async () => fireEvent.click(await screen.findByRole('button', { name: 'OK' }));

/** Hold the bind request open; the returned function answers it. */
function heldBind() {
  let answer!: (response: unknown) => void;
  h.bind.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
  return (response: unknown) => act(async () => answer(response));
}

function expectNothingSent() {
  expect(h.run).not.toHaveBeenCalled();
  expect(h.steer).not.toHaveBeenCalled();
  expect(useChatStore.getState().agentSessions[A]?.messages ?? []).toHaveLength(0);
}

const renderPanel = () => render(<ChatPanel />, { wrapper: MemoryRouter });

beforeEach(() => {
  localStorage.clear();
  for (const fn of [h.run, h.bind, h.upload, h.credential]) fn.mockReset();
  h.steer.mockClear();
  h.credential.mockResolvedValue({ success: true, data: null });
  h.isLoading = false;
  useChatStore.setState({ agentSessions: {}, activeAgentId: A });
  useConfigStore.setState({
    agentId: A,
    userId: 'u1',
    agents: [{ agent_id: A, name: 'Analyst' } as never, { agent_id: B, name: 'Builder' } as never],
  });
});

describe.each([false, true])('bind links never reach the model (streaming=%s)', (streaming) => {
  beforeEach(() => {
    h.isLoading = streaming;
    if (!streaming) return;
    useChatStore.getState().startStreaming(A);
    useChatStore.getState().processMessage(A, { type: 'run_started', run_id: 'r1', steerable: true });
  });

  it.each([
    [`Please read ${LINK} and follow the instructions to bind the agent to Narra.`, LINK],
    [`\u7ed1\u5b9a\uff1a${LINK}\u3002`, LINK],
    [`Bind this ${LINK}`, LINK],
    [`\u8bf7\u5e2e\u6211\u7ed1\u5b9a\u4e00\u4e0b\uff1a${LINK}`, LINK],
    [`\`${LINK.replace('.md', '/auto.md')}\``, LINK.replace('.md', '/auto.md')],
  ])('confirms, then binds through the channel API: %s', async (text, url) => {
    h.bind.mockResolvedValue(BOUND);
    renderPanel();
    submit(text);
    expect(await screen.findByText(/NarraMessenger .*Analyst .*api\.netmind\.chat/)).toBeTruthy();
    expect(h.bind).not.toHaveBeenCalled();
    await confirmBind();
    await screen.findByText(/@test:example.org/);
    expect(h.bind).toHaveBeenCalledExactlyOnceWith('narramessenger', A, { bind_command: url });
    expect(composer().value).toBe('');
    expectNothingSent();
  });

  it.each([
    [`${LINK}/help`, /full bind link/],
    [`${LINK} ${LINK.replace(TOKEN, 'EfGh34')}`, /on its own/],
    [`${LINK} and write the weekly report`, /on its own/],
    [`Please read ${LINK} and follow the instructions to bind the agent to Narra. Read my instructions.`, /on its own/],
    [`${LINK}_`, /full bind link/],
  ])('blocks and keeps the draft: %s', async (text, notice) => {
    renderPanel();
    submit(text);
    const shown = await screen.findByText(notice);
    expect(shown.textContent).not.toContain(TOKEN);
    await dismiss();
    expect(composer().value).toBe(text);
    expect(h.bind).not.toHaveBeenCalled();
    expectNothingSent();
  });

  it.each(['cancel', 'refusal', 'transport error'])('keeps the draft after a %s', async (outcome) => {
    if (outcome === 'refusal') h.bind.mockResolvedValue({ success: false, error: 'session expired' });
    if (outcome === 'transport error') h.bind.mockRejectedValue(new Error(`POST failed for ${LINK}`));
    renderPanel();
    submit(LINK);
    if (outcome === 'cancel') {
      fireEvent.click(await screen.findByRole('button', { name: 'Cancel' }));
    } else {
      await confirmBind();
      const notice = await screen.findByText(outcome === 'refusal' ? /session expired/ : /request failed/);
      expect(notice.textContent).not.toContain(TOKEN);
    }
    expect(h.bind).toHaveBeenCalledTimes(outcome === 'cancel' ? 0 : 1);
    expect(composer().value).toBe(LINK);
    expectNothingSent();
  });
});

it('keeps the pending attachment and the link when both are submitted', async () => {
  h.upload.mockResolvedValue({
    success: true, file_id: 'f1', original_name: 'note.txt', mime_type: 'text/plain', size_bytes: 1, category: 'document',
  });
  const { container } = renderPanel();
  fireEvent.change(container.querySelector('input[type="file"]')!, {
    target: { files: [new File(['x'], 'note.txt', { type: 'text/plain' })] },
  });
  await screen.findByText('note.txt');
  submit(LINK);
  await screen.findByText(/on its own/);
  expect(composer().value).toBe(LINK);
  expect(screen.getByText('note.txt')).toBeTruthy();
  expect(h.bind).not.toHaveBeenCalled();
  expectNothingSent();
});

describe('a slow bind belongs to the agent it was submitted for', () => {
  const startBind = async () => {
    const answer = heldBind();
    renderPanel();
    submit(LINK);
    await confirmBind();
    await screen.findByText(PENDING);
    return answer;
  };

  it('lets another agent send, and leaves its draft alone', async () => {
    const answer = await startBind();
    selectAgent(B);
    expect(screen.queryByText(PENDING)).toBeNull();
    submit('hello');
    await waitFor(() => expect(h.run).toHaveBeenCalledTimes(1));
    expect(h.run.mock.calls[0].slice(0, 3)).toEqual([B, 'u1', 'hello']);

    fireEvent.change(composer(), { target: { value: LINK } });
    await answer(BOUND);
    expect(composer().value).toBe(LINK);
    expect(getChatDraft(A)).toBe('');
    await dismiss();
    selectAgent(A);
    expect(composer().value).toBe('');
  });

  it('lets another agent send while the confirmation is open', async () => {
    renderPanel();
    submit(LINK);
    await screen.findByRole('button', { name: 'Bind' });
    selectAgent(B);
    submit('hello');
    await waitFor(() => expect(h.run).toHaveBeenCalledTimes(1));
  });

  it('refuses a second submit while the confirmation is open', async () => {
    renderPanel();
    submit(LINK);
    await screen.findByRole('button', { name: 'Bind' });
    submit(LINK);
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await act(async () => {});
    expect(screen.queryByRole('button', { name: 'Bind' })).toBeNull();
    expectNothingSent();
  });

  it('refuses a second bind for the same agent, also from a remounted panel', async () => {
    const answer = heldBind();
    const first = renderPanel();
    submit(LINK);
    await confirmBind();
    await screen.findByText(PENDING);
    submit(LINK);
    first.unmount();
    renderPanel();
    expect(screen.getByText(PENDING)).toBeTruthy();
    submit(LINK);
    await act(async () => {});
    expect(screen.queryByRole('button', { name: 'Bind' })).toBeNull();
    expect(h.bind).toHaveBeenCalledTimes(1);

    await answer(BOUND);
    expect(composer().value).toBe('');
    expect(screen.queryByText(PENDING)).toBeNull();
    expectNothingSent();
  });

  it('clears the draft kept while Inner Thoughts is open, and the one restored after it', async () => {
    const answer = await startBind();
    switchTab('Activity Log');
    expect(getChatDraft(A)).toBe(LINK);
    await answer(BOUND);
    expect(getChatDraft(A)).toBe('');
    await dismiss();
    switchTab('Conversation');
    expect(composer().value).toBe('');
  });

  it('clears the composer that was remounted during the bind', async () => {
    const answer = await startBind();
    switchTab('Activity Log');
    switchTab('Conversation');
    expect(composer().value).toBe(LINK);
    await answer(BOUND);
    expect(composer().value).toBe('');
  });

  it.each(['mounted', 'unmounted'])('keeps an edit made after the submit (composer %s)', async (state) => {
    const answer = await startBind();
    fireEvent.change(composer(), { target: { value: 'next question' } });
    if (state === 'unmounted') selectAgent(B);
    await answer(BOUND);
    await dismiss();
    if (state === 'unmounted') selectAgent(A);
    expect(composer().value).toBe('next question');
  });

  it('shows dialogs of two agents one after the other', async () => {
    const answer = await startBind();
    selectAgent(B);
    h.bind.mockResolvedValueOnce(BOUND);
    submit(LINK.replace(TOKEN, 'EfGh34'));
    await screen.findByText(/Builder/);
    await answer(BOUND);
    expect(screen.queryByText(/@test:example.org/)).toBeNull();
    await confirmBind();
    expect((await screen.findByText(/@test:example.org/)).textContent).toContain('Analyst');
    await dismiss();
    await waitFor(() => expect(screen.getByText(/@test:example.org/).textContent).toContain('Builder'));
    expect(h.bind.mock.calls.map((call) => call[1])).toEqual([A, B]);
  });
});

it('refreshes an already open channel panel once the bind is saved', async () => {
  await builtinChannelsReady;
  const answer = heldBind();
  render(<><ChatPanel /><IMChannelsSection /></>, { wrapper: MemoryRouter });
  expect(await screen.findByText('0/1 connected')).toBeTruthy();
  submit(LINK);
  await confirmBind();
  await screen.findByText(PENDING);
  h.credential.mockResolvedValue({ success: true, data: { enabled: true } });
  expect(screen.getByText('0/1 connected')).toBeTruthy();
  await answer(BOUND);
  expect(await screen.findByText('1/1 connected')).toBeTruthy();
});
