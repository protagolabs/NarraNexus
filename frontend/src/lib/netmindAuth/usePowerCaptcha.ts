/** Power uses Enterprise policy-based challenges bound to a disabled HTML button. */
import { useCallback, useEffect, useRef, useState } from 'react';

export type PowerProof<A extends 'login' | 'register'> = {
  recaptchaToken: string;
  recaptchaAction: A;
  recaptchaKey: string;
};

const siteKey = (import.meta.env.VITE_POWER_RECAPTCHA_SITE_KEY ??
  '6LfHh48tAAAAAElfIyPiZpSXAe8atduqKa74ot_F').trim();
let sequence = 0;

// Give each submission its own binding. A late callback from a cancelled
// challenge must never authorize another submission, even for the same action.
function challenge(action: 'login' | 'register', signal: AbortSignal): Promise<string> {
  return new Promise((resolve) => {
    const button = document.createElement('button');
    const script = document.createElement('script');
    const name = 'powerRecaptcha' + ++sequence;
    const callbacks = window as unknown as Record<string, unknown>;
    button.type = 'button';
    button.hidden = button.disabled = true;
    button.className = 'g-recaptcha';
    button.dataset.sitekey = siteKey;
    button.dataset.action = action;
    button.dataset.callback = name;
    button.dataset.errorCallback = name + 'Error';

    // Enterprise inserts badge frames outside the trigger. Leave any
    // existing widgets alone and release this round's frames on completion.
    const badgeSelector = 'body > div > .grecaptcha-badge';
    const existing = new Set(document.querySelectorAll(badgeSelector));
    let finished = false;
    let checking = false;
    const cancel = () => finish('');
    const observer = new MutationObserver(() => {
      if (button.disabled) return;
      observer.disconnect();
      checking = true;
      window.clearTimeout(timer);
      timer = window.setTimeout(cancel, 120_000);
      button.click();
    });
    let timer = window.setTimeout(cancel, 15_000);
    function finish(token: string) {
      if (finished) return;
      finished = true;
      document.querySelectorAll(badgeSelector).forEach((badge) => {
        if (!existing.has(badge)) badge.remove();
      });
      window.clearTimeout(timer);
      observer.disconnect();
      signal.removeEventListener('abort', cancel);
      delete callbacks[name];
      delete callbacks[name + 'Error'];
      button.remove();
      script.remove();
      resolve(token);
    }
    callbacks[name] = (token: string) => {
      if (checking) finish(token?.trim() || '');
    };
    callbacks[name + 'Error'] = cancel;
    signal.addEventListener('abort', cancel);
    observer.observe(button, { attributes: true, attributeFilter: ['disabled'] });
    script.async = true;
    script.onerror = cancel;
    script.src = 'https://www.recaptcha.net/recaptcha/enterprise.js?' +
      new URLSearchParams({ render: siteKey });
    document.body.appendChild(button);
    try {
      document.head.appendChild(script);
    } catch {
      cancel();
    }
  });
}

export function usePowerCaptcha<A extends 'login' | 'register'>(action: A) {
  const active = useRef<AbortController | null>(null);
  const [checking, setChecking] = useState(false);
  const cancel = useCallback(() => active.current?.abort(), []);
  useEffect(() => cancel, [cancel]);

  const verify = useCallback(async (): Promise<PowerProof<A> | null> => {
    if (active.current || !siteKey) return null;
    const controller = new AbortController();
    active.current = controller;
    setChecking(true);
    try {
      const token = await challenge(action, controller.signal);
      if (!token || controller.signal.aborted) return null;
      return { recaptchaToken: token, recaptchaAction: action, recaptchaKey: siteKey };
    } finally {
      active.current = null;
      setChecking(false);
    }
  }, [action]);

  return { verify, checking, cancel };
}
