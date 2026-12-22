/** Power's Enterprise policy challenge. Each frame owns exactly one widget. */
import { useCallback, useEffect, useRef, useState } from 'react';
import { isTauri } from '../tauri';
import { getNetmindConfig } from '../runtimeConfig';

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

// The native main WebView never evaluates remote scripts. Only a hosted HTTPS
// page receives a port, and neither credentials nor native handles cross it.
function challenge(action: Action, siteKey: string, signal: AbortSignal): Promise<string | null> {
  const origin = isTauri()
    ? (getNetmindConfig().authApi === 'https://auth-api.netmind.ai'
      ? 'https://agent.narra.nexus' : 'https://dev-agent.narra.nexus')
    : location.origin;
  return new Promise((resolve, reject) => {
    const frame = document.createElement('iframe');
    const { port1, port2 } = new MessageChannel();
    let checking = false;
    let finished = false;
    let timer = window.setTimeout(() => finish(null, 'unavailable'), 15_000);
    const cancel = () => finish(null);

    function finish(token: string | null, reason?: CaptchaError['reason']) {
      if (finished) return;
      finished = true;
      signal.removeEventListener('abort', cancel);
      window.clearTimeout(timer);
      port1.close();
      port2.close();
      // Destroy the entire SDK context, including any open challenge frames.
      frame.remove();
      if (reason) reject(new CaptchaError(reason));
      else resolve(token);
    }

    port1.onmessage = ({ data }) => {
      if (finished) return;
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
    document.body.appendChild(frame);
  });
}

export function usePowerCaptcha<A extends Action>(action: A) {
  const active = useRef<AbortController | null>(null);
  const [checking, setChecking] = useState(false);
  const cancel = useCallback(() => active.current?.abort(), []);
  useEffect(() => cancel, [cancel]);

  const verify = useCallback(async (): Promise<PowerProof<A> | null> => {
    if (active.current) return null;
    const controller = new AbortController();
    active.current = controller;
    setChecking(true);
    try {
      const siteKey = powerSiteKey();
      const token = await challenge(action, siteKey, controller.signal);
      if (!token || controller.signal.aborted) return null;
      return { recaptchaToken: token, recaptchaAction: action, recaptchaKey: siteKey };
    } finally {
      active.current = null;
      setChecking(false);
    }
  }, [action]);

  return { verify, checking, cancel };
}
