/** Power's Enterprise policy challenge. Each frame owns exactly one widget. */
import { useCallback, useEffect, useRef } from 'react';
import i18n from '@/i18n';
import { invokeTauri, isTauri, listenTauri } from '../tauri';
import { desktopCaptchaOrigin } from '../runtimeConfig';

type Action = 'login' | 'register';
export type PowerProof<A extends Action> = {
  recaptchaToken: string;
  recaptchaAction: A;
  recaptchaKey: string;
};

export function powerSiteKey(): string {
  const runtime = (window as unknown as {
    __NARRANEXUS_CONFIG__?: { powerRecaptchaSiteKey?: unknown };
  }).__NARRANEXUS_CONFIG__?.powerRecaptchaSiteKey;
  return (typeof runtime === 'string' && runtime.trim()) ||
    import.meta.env.VITE_POWER_RECAPTCHA_SITE_KEY?.trim() ||
    '6LfHh48tAAAAAElfIyPiZpSXAe8atduqKa74ot_F';
}

export class CaptchaError extends Error {
  readonly reason: 'unavailable' | 'failed' | 'timeout';
  constructor(reason: CaptchaError['reason']) {
    super(reason);
    this.reason = reason;
  }
}

// macOS menu shortcuts are handled by the application even while focus is
// inside a cross-origin challenge. Each listener belongs to one submission.
async function desktopControls(button: HTMLButtonElement, cancel: () => void, done: () => boolean) {
  // Reserve before awaiting listener registration. The counter survives reloads.
  const generation = await invokeTauri<number>('reserve_power_challenge');
  if (done()) return () => {};
  const attempt = Array.from(crypto.getRandomValues(new Uint8Array(16)),
    b => b.toString(16).padStart(2, '0')).join('');
  const remove = await listenTauri('power-cancel-' + attempt, cancel);
  const removeFocus = await listenTauri('power-focus-' + attempt, () => button.focus());
  const cleanup = () => {
    remove?.();
    removeFocus?.();
    void invokeTauri('power_challenge_menu', { attempt, generation, enabled: false }).catch(() => {
      console.warn('Could not remove verification menu');
    });
  };
  try {
    if (!remove || !removeFocus) throw new Error('Native event channel unavailable');
    if (done()) return cleanup;
    const installed = await invokeTauri<boolean>('power_challenge_menu', { attempt, generation, enabled: true });
    if (installed !== true || done()) return cleanup;
    button.textContent += ' (⌘.)';
    button.setAttribute('aria-keyshortcuts', 'Meta+.');
    return cleanup;
  } catch (error) {
    cleanup();
    throw error;
  }
}

// The native main WebView never evaluates remote scripts. Only a hosted HTTPS
// page receives a port, and neither credentials nor native handles cross it.
function challenge(action: Action, siteKey: string, signal: AbortSignal): Promise<string | null> {
  const origin = isTauri() ? desktopCaptchaOrigin() : location.origin;
  return new Promise((resolve, reject) => {
    const previous = document.activeElement;
    const dialog = document.createElement('dialog');
    dialog.setAttribute('aria-label', 'reCAPTCHA');
    dialog.style.cssText = 'margin:auto;width:100%;height:100%;max-width:none;max-height:none;background:transparent;padding:0;border:0';
    const frame = document.createElement('iframe');
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = `reCAPTCHA · ${i18n.t('common.cancel')}`;
    button.className = 'absolute bottom-2 left-1/2 -translate-x-1/2 rounded bg-white px-3 py-1 text-black';
    const { port1, port2 } = new MessageChannel();
    let checking = false;
    let finished = false;
    let timer = window.setTimeout(() => finish(null, 'unavailable'), 15_000);
    const cancel = () => finish(null);
    let releaseControls: (() => void) | undefined;
    if (isTauri() && /Mac/.test(navigator.platform)) {
      void desktopControls(button, cancel, () => finished).then(cleanup => {
        if (finished) cleanup();
        else releaseControls = cleanup;
      }).catch(() => {
        // Keep the visible button and DOM keyboard paths on older launchers.
      });
    }

    // Older WKWebView lacks native dialog support and inert. Keep focus and
    // assistive navigation inside the overlay until the attempt settles.
    const hidden = new Map<Element, string | null>();
    const contain = (event: FocusEvent) => {
      if (!dialog.contains(event.target as Node)) button.focus();
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      event.stopPropagation();
      cancel();
    };

    function finish(token: string | null, reason?: CaptchaError['reason']) {
      if (finished) return;
      finished = true;
      releaseControls?.();
      signal.removeEventListener('abort', cancel);
      window.clearTimeout(timer);
      port1.close();
      port2.close();
      // Destroy the entire SDK context, including any open challenge frames.
      document.removeEventListener('focusin', contain, true);
      document.removeEventListener('keydown', escape, true);
      hidden.forEach((value, node) => {
        if (value === null) node.removeAttribute('aria-hidden');
        else node.setAttribute('aria-hidden', value);
      });
      dialog.close?.();
      dialog.remove();
      if (previous instanceof HTMLElement) requestAnimationFrame(() => {
        if (previous.isConnected && document.activeElement === document.body) previous.focus();
      });
      if (reason) reject(new CaptchaError(reason));
      else resolve(token);
    }

    port1.onmessage = ({ data }) => {
      if (finished) return;
      if (data?.phase === 'cancelled') return cancel();
      if (data?.phase === 'checking' && !checking) {
        checking = true;
        window.clearTimeout(timer);
        timer = window.setTimeout(() => finish(null, 'timeout'), 120_000);
      } else if (checking && data?.phase === 'verified' &&
                 typeof data.token === 'string' && data.token.trim()) {
        finish(data.token.trim());
      } else {
        finish(null, checking ? 'failed' : 'unavailable');
      }
    };
    frame.title = 'reCAPTCHA';
    frame.setAttribute('sandbox', 'allow-scripts allow-same-origin allow-forms');
    frame.style.cssText = 'position:fixed;inset:0 0 52px;width:100%;height:calc(100% - 52px);border:0;z-index:2147483646';
    frame.src = origin + '/power-captcha.html';
    frame.onerror = () => finish(null, 'unavailable');
    frame.onload = () => {
      if (finished) return;
      try {
        frame.contentWindow!.postMessage({ siteKey, action }, origin, [port2]);
      } catch {
        finish(null, 'unavailable');
      }
    };
    signal.addEventListener('abort', cancel);
    button.onclick = cancel;
    dialog.oncancel = cancel;
    dialog.append(frame, button);
    document.body.appendChild(dialog);
    try {
      if (typeof dialog.showModal === 'function') {
        dialog.showModal();
      } else {
        dialog.setAttribute('open', '');
        dialog.setAttribute('role', 'dialog');
        dialog.setAttribute('aria-modal', 'true');
        dialog.style.cssText += ';display:block;position:fixed;inset:0;z-index:2147483647';
        document.addEventListener('focusin', contain, true);
        document.addEventListener('keydown', escape, true);
        button.focus();
        for (const node of Array.from(document.body.children)) {
          if (node === dialog) continue;
          hidden.set(node, node.getAttribute('aria-hidden'));
          node.setAttribute('aria-hidden', 'true');
        }
      }
      button.focus();
    } catch {
      finish(null, 'unavailable');
    }
  });
}

export function usePowerCaptcha<A extends Action>(action: A) {
  const active = useRef<AbortController | null>(null);
  const cancel = useCallback(() => active.current?.abort(), []);
  useEffect(() => cancel, [cancel]);

  const verify = useCallback(async (): Promise<PowerProof<A> | null> => {
    if (active.current) return null;
    const controller = new AbortController();
    active.current = controller;
    try {
      const siteKey = powerSiteKey();
      const token = await challenge(action, siteKey, controller.signal);
      if (!token || controller.signal.aborted) return null;
      return { recaptchaToken: token, recaptchaAction: action, recaptchaKey: siteKey };
    } finally {
      active.current = null;
    }
  }, [action]);

  return { verify };
}
