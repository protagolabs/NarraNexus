/**
 * @file_name: useChatChannelBind.ts
 * @description: Runs a bind command typed into the chat composer through the channel API.
 *
 * Keeps one-time bind links out of model turns and steer messages.
 */
import { useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { create } from 'zustand';

import { useNotice } from '@/components/ui/ConfirmDialog';
import { api } from '@/lib/api';
import { discardChatDraft } from '@/lib/chatDrafts';
import type { NarramessengerBindResponse } from '@/types';

import { classifyBindDraft, type BindDraft } from './bindDraft';
import { announceChannelBound } from './channelBoundEvent';

const CHANNEL = 'narramessenger';

const BLOCKED_NOTICE = {
  unrecognized: 'chat.bindLink.unrecognized',
  notAlone: 'chat.bindLink.notAlone',
} as const;

export interface ComposerDraft {
  agentId: string;
  agentName: string;
  text: string;
  hasAttachments: boolean;
}

// Agents with a bind request in flight. Module scope because the request
// outlives the chat panel that sent it, and the link can be claimed only once.
const useBindRequests = create<{ agentIds: readonly string[] }>(() => ({ agentIds: [] }));

async function requestBind(agentId: string, url: string): Promise<NarramessengerBindResponse | undefined> {
  useBindRequests.setState((s) => ({ agentIds: [...s.agentIds, agentId] }));
  try {
    return await api.channelBind<NarramessengerBindResponse>(CHANNEL, agentId, { bind_command: url });
  } catch {
    // A transport error can include the request, and the request carries the link.
    return undefined;
  } finally {
    useBindRequests.setState((s) => ({ agentIds: s.agentIds.filter((id) => id !== agentId) }));
  }
}

export function useChatChannelBind(currentAgentId: string) {
  const { t } = useTranslation();
  const { confirm, notifyError, notifyDone, dialog } = useNotice();
  const pending = useBindRequests((s) => s.agentIds.includes(currentAgentId));
  const busyAgents = useRef(new Set<string>());

  // useNotice shows one dialog at a time and drops the one it replaces without
  // settling it, so binds of different agents have to take turns.
  const lastDialog = useRef<Promise<unknown>>(Promise.resolve());
  const inTurn = <T>(open: () => Promise<T>): Promise<T> => {
    const settled = lastDialog.current.then(open);
    lastDialog.current = settled;
    return settled;
  };

  const handle = async (draft: Exclude<BindDraft, { kind: 'none' }>, { agentId, agentName, text }: ComposerDraft) => {
    if (draft.kind === 'blocked') {
      await inTurn(() => notifyError(t(BLOCKED_NOTICE[draft.reason])));
      return;
    }
    const label = `NarraMessenger · ${agentName} (${draft.host})`;
    const accepted = await inTurn(() => confirm({
      title: t('awareness.generic.bind'),
      message: label,
      confirmText: t('awareness.generic.bind'),
      cancelText: t('common.cancel'),
    }));
    if (!accepted) return;

    const result = await requestBind(agentId, draft.url);
    const boundAs = result?.success && result.data?.matrix_user_id;
    if (!boundAs) {
      await inTurn(() => notifyError(`${label} — ${result?.error || t('awareness.generic.errBind')}`));
      return;
    }
    discardChatDraft(agentId, text);
    announceChannelBound({ agentId, channel: CHANNEL });
    await inTurn(() => notifyDone(`${label} — ${t('awareness.generic.boundAs', { name: boundAs })}`));
  };

  /** True when the draft involves a bind link: it is dealt with here and must not be sent. */
  const intercept = (submitted: ComposerDraft): boolean => {
    const draft = classifyBindDraft(submitted.text, submitted.hasAttachments);
    if (draft.kind === 'none') return false;
    const { agentId } = submitted;
    if (!busyAgents.current.has(agentId) && !useBindRequests.getState().agentIds.includes(agentId)) {
      busyAgents.current.add(agentId);
      void handle(draft, submitted).finally(() => busyAgents.current.delete(agentId));
    }
    return true;
  };

  return { intercept, pending, dialog };
}
