/** Keep one-time channel setup commands out of model turns and steer messages. */
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useNotice } from '@/components/ui/ConfirmDialog';
import { api } from '@/lib/api';
import type { NarramessengerBindResponse } from '@/types';

// Match only the official hosts and known paths. Never forward a surrounding
// instruction, query string or arbitrary URL to the credential service.
const guide = /(?:^|[\s(<]|[\u0080-\uffff])https:\/\/(api(?:-test)?\.netmind\.chat)\/([\w-]+)\/setup-guide(\/auto)?\.md(?=$|[\s)>.,!?]|[\u0080-\uffff])/i;

export function useChatChannelBind() {
  const { t } = useTranslation();
  const { confirm, notifyError, notifyDone, dialog } = useNotice();
  const [pending, setPending] = useState(false);

  // A synchronous miss keeps normal send/steer timing unchanged.
  function matchBind(text: string) {
    const match = guide.exec(text);
    if (!match) return null;
    const [, host, token, auto] = match;
    const url = `https://${host}/${token}/setup-guide${auto ? '/auto' : ''}.md`;
    return async (agentId: string, name: string, clearDraft: () => void) => {
      const label = `NarraMessenger · ${name} (${host})`;
      const accepted = await confirm({
        title: t('awareness.generic.bind'),
        message: label,
        confirmText: t('awareness.generic.bind'),
        cancelText: t('common.cancel'),
      });
      if (!accepted) return;
      setPending(true);
      let result: NarramessengerBindResponse | undefined;
      try {
        result = await api.channelBind<NarramessengerBindResponse>('narramessenger', agentId, { bind_command: url });
      } catch {
        // A transport error can include the request. Keep the link out of notices.
      } finally {
        setPending(false);
      }
      if (!result?.success || !result.data?.matrix_user_id) {
        await notifyError(`${label} — ${result?.error || t('awareness.generic.errBind')}`);
        return;
      }
      clearDraft();
      await notifyDone(`${label} — ${t('awareness.generic.boundAs', { name: result.data.matrix_user_id })}`);
    };
  }

  return { matchBind, pending, dialog };
}
