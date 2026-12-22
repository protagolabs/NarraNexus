/**
 * @file_name: useNetmindAuth.ts
 * @description: NetMind login orchestration for the cloud login page.
 * Three entry actions — emailLogin, OAuth (popup + postMessage), and
 * bandType binding — all converge on `api.netmindLogin(loginToken)` which
 * trades the NetMind loginToken for our own JWT. The caller's onSuccess
 * receives the backend response AND the raw loginToken (to stash for
 * Phase 2/3).
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { usePowerCaptcha } from './usePowerCaptcha';
import i18n from '@/i18n';
import { api } from '@/lib/api';
import type { NetmindLoginResponse } from '@/types/api';
import { NetmindApiError, netmindPost } from './request';
import { baseRequestParams } from './constants';
import { getNetmindConfig } from '@/lib/runtimeConfig';
import { isTauri, openNetmindOAuth, takeNetmindOAuthResult } from '@/lib/tauri';
import { encryptPassword, generateRandomString } from './crypto';
import type { AuthBindInfo, NetmindUser } from './types';

/** Decode a bridged OAuth payload — the Rust side may hand back either the
 * URI-encoded fragment (opener-shim path) or a plain JSON string (URL-match
 * path). decodeURIComponent is a safe no-op on plain JSON (no % escapes). */
function decodeOAuthPayload(
  raw: string,
): { type?: string; code?: string; state?: string } | null {
  let s = raw;
  try {
    s = decodeURIComponent(raw);
  } catch {
    s = raw; // stray % in plain JSON — parse as-is
  }
  try {
    return JSON.parse(s);
  } catch {
    return null;
  }
}

/** Origin of the NetMind accounts site, or '' when it is not configured. */
function accountsOrigin(): string {
  try {
    return new URL(getNetmindConfig().accountsUrl).origin;
  } catch {
    return '';
  }
}

type OAuthType = 'GOOGLE' | 'MICROSOFT' | 'GITHUB';

interface NetmindLoginPayload { loginToken?: string; user?: NetmindUser }

interface Options {
  source?: string;
  onSuccess?: (res: NetmindLoginResponse, loginToken: string) => void;
}

export function useNetmindAuth({ source, onSuccess }: Options = {}) {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [bindInfo, setBindInfo] = useState<AuthBindInfo | null>(null);
  // Always-current handleAuthCallback for the desktop poll loop (which is set up
  // in startOAuth, defined before handleAuthCallback below).
  const handleAuthCallbackRef = useRef<
    ((code: string, state: string) => Promise<void>) | null
  >(null);
  // Guards the desktop OAuth poll interval so a second click doesn't stack loops.
  const oauthPollRef = useRef<number | null>(null);
  // The browser popup this page opened; the only window whose `auth` message counts.
  const oauthPopupRef = useRef<Window | null>(null);

  const exchange = useCallback(
    async (loginToken: string) => {
      const res = await api.netmindLogin(loginToken, source);
      onSuccess?.(res, loginToken);
    },
    [source, onSuccess],
  );

  const { verify, checking, cancel } = usePowerCaptcha('login');
  const signingIn = useRef(false);
  const emailLogin = useCallback(
    async (email: string, password: string) => {
      if (signingIn.current) return;
      signingIn.current = true;
      setLoading(true);
      setError('');
      const proof = await verify();
      if (!proof) {
        signingIn.current = false;
        setLoading(false);
        setError(`reCAPTCHA — ${i18n.t('common.retry')}`);
        return;
      }
      // Two try blocks on purpose: only the FIRST call goes browser->NetMind
      // directly, i.e. is invisible to our server and needs the report. The
      // exchange afterwards hits our own backend, which already logs its
      // failures as [login-funnel] — reporting it here too would double-count
      // it under the wrong label.
      let loginToken = '';
      try {
        const signStr = generateRandomString();
        const data = await netmindPost<NetmindLoginPayload>('/user/emailLogin', {
          ...baseRequestParams(),
          email,
          password: encryptPassword(password, signStr),
          signStr,
          ...proof,
        });
        // "success but no token" is a protocol break, not a credential
        // rejection — a bare Error routes it to connectionFailed ("try again"),
        // NOT invalidCredentials (which would send the user to change a password
        // that was never wrong, straight into the reset dead-loop).
        if (!data.loginToken) throw new Error('Login failed');
        loginToken = data.loginToken;
      } catch (e) {
        const message = e instanceof Error ? e.message : 'Login failed';
        // A real upstream rejection (NetmindApiError) → one generic credential
        // message, so NetMind's distinct "user not found" vs "wrong password"
        // text can't enumerate registered emails. A transport failure (offline
        // / DNS / a 502 gateway page) is NOT the user's password being wrong —
        // show connectionFailed so an outage doesn't read as "you typed it
        // wrong". The real message always goes to the funnel for diagnosis.
        const captchaFailure = /captcha|human verification|人机验证/i.test(message);
        setError(
          captchaFailure ? `reCAPTCHA — ${i18n.t('common.retry')}` :
          e instanceof NetmindApiError
            ? i18n.t('pages.login.invalidCredentials')
            : i18n.t('pages.login.connectionFailed'),
        );
        api.reportAuthFunnel('netmind_email_login_failed', email, message.replaceAll(proof.recaptchaToken, '[redacted]'));
        signingIn.current = false;
        setLoading(false);
        return;
      }
      try {
        await exchange(loginToken);
      } catch (e) {
        setError(e instanceof Error ? e.message : 'Login failed');
      } finally {
        signingIn.current = false;
        setLoading(false);
      }
    },
    [exchange, verify],
  );

  const startOAuth = useCallback((type: OAuthType) => {
    const { accountsUrl, authApi } = getNetmindConfig();
    sessionStorage.setItem('nm-oauth-type', type);
    const url = `${accountsUrl}/auth.html?authApi=${authApi}/user/loginMsg/${type}`;
    // Browser: WKWebView blocks window.open + cross-window postMessage, so this
    // path is browser-only — keep the popup + `message` listener below.
    if (!isTauri()) {
      oauthPopupRef.current = window.open(url, '', 'popup=1,width=600,height=650');
      return;
    }
    // Desktop: the Rust bridge opens auth.html in a child webview and buffers
    // the {code,state} result. Poll for it (delivery that doesn't depend on a
    // live Tauri event listener). Stop on first result or after ~3 min.
    void openNetmindOAuth(url);
    if (oauthPollRef.current !== null) {
      window.clearInterval(oauthPollRef.current);
    }
    let elapsed = 0;
    const iv = window.setInterval(async () => {
      elapsed += 800;
      const raw = await takeNetmindOAuthResult();
      if (raw) {
        window.clearInterval(iv);
        oauthPollRef.current = null;
        const msg = decodeOAuthPayload(raw);
        if (msg?.type === 'auth' && msg.code && msg.state) {
          void handleAuthCallbackRef.current?.(msg.code, msg.state);
        }
      } else if (elapsed >= 180000) {
        window.clearInterval(iv);
        oauthPollRef.current = null;
      }
    }, 800);
    oauthPollRef.current = iv;
  }, []);

  const handleAuthCallback = useCallback(
    async (code: string, state: string) => {
      setLoading(true);
      setError('');
      try {
        const data = await netmindPost<NetmindLoginPayload & AuthBindInfo>(
          '/user/userCallBack',
          {
            ...baseRequestParams(),
            authCallbackStr: JSON.stringify({ code, state }),
            oauthType: sessionStorage.getItem('nm-oauth-type') || '',
          },
        );
        if (data.loginToken) {
          // Backend exchange failures are server-logged already — keep them
          // out of the report (same split as emailLogin above).
          try {
            await exchange(data.loginToken);
          } catch (e) {
            setError(e instanceof Error ? e.message : 'OAuth failed');
          }
        } else {
          setBindInfo(data as AuthBindInfo);
        }
      } catch (e) {
        const message = e instanceof Error ? e.message : 'OAuth failed';
        // Transport failure → connectionFailed (not bare "Failed to fetch");
        // an upstream OAuth rejection keeps its message. Report either way.
        setError(e instanceof NetmindApiError ? message : i18n.t('pages.login.connectionFailed'));
        // Direct browser->NetMind call — report or the server never sees it.
        api.reportAuthFunnel('netmind_oauth_failed', undefined, message);
      } finally {
        setLoading(false);
      }
    },
    [exchange],
  );
  // Keep the ref current so the desktop poll loop always calls the latest.
  handleAuthCallbackRef.current = handleAuthCallback;

  const submitBind = useCallback(
    async (extra: { email?: string; verifyCode?: string } = {}) => {
      if (!bindInfo) return;
      setLoading(true);
      setError('');
      try {
        const params: Record<string, unknown> = {
          ...baseRequestParams(),
          bandType: bindInfo.bandType,
          identifyCode: bindInfo.identifyCode,
          email: bindInfo.thirdEmail || bindInfo.canBandEmail,
        };
        if (bindInfo.bandType === 1) {
          params.email = extra.email;
          params.verifyCode = extra.verifyCode;
        }
        const data = await netmindPost<NetmindLoginPayload>('/user/userCallBack', params);
        // Protocol break, not an upstream rejection — bare Error → connectionFailed
        // (never echoes the dev string 'Bind failed' to the user).
        if (!data.loginToken) throw new Error('Bind failed');
        setBindInfo(null);
        await exchange(data.loginToken);
      } catch (e) {
        // Upstream rejection (wrong verify code) is actionable — keep it;
        // transport failure → connectionFailed.
        setError(e instanceof NetmindApiError ? e.message : i18n.t('pages.login.connectionFailed'));
      } finally {
        setLoading(false);
      }
    },
    [bindInfo, exchange],
  );

  const closeBind = useCallback(() => setBindInfo(null), []);

  // Forgot-password (NetMind). Two-step, no reCAPTCHA: send a code to the
  // email (sendCode type=2), then reset with code + new password. Both call
  // NetMind directly, like emailLogin. Return true on success so the UI can
  // advance to the next step / close.
  const sendResetCode = useCallback(async (email: string): Promise<boolean> => {
    setLoading(true);
    setError('');
    try {
      await netmindPost('/register/sendCode', { ...baseRequestParams(), email, type: 2 });
      return true;
    } catch (e) {
      const message = e instanceof Error ? e.message : 'Failed to send code';
      api.reportAuthFunnel('netmind_reset_code_failed', email, message);
      // Anti-enumeration: masking the TEXT isn't enough — whether the UI
      // advances to the code-entry step is itself a clean registered/not signal.
      // So on an upstream REJECTION (e.g. "email not registered") advance anyway
      // (return true) with no error, exactly as if a code were sent. Only a real
      // TRANSPORT failure stops the flow. (An attacker hitting NetMind's endpoint
      // directly still enumerates — that residual is NetMind/backend's uniform-
      // response job, tracked with the send-code follow-up.)
      if (e instanceof NetmindApiError) {
        setError('');
        return true;
      }
      setError(i18n.t('pages.login.connectionFailed'));
      return false;
    } finally {
      setLoading(false);
    }
  }, []);

  const resetPassword = useCallback(
    async (email: string, code: string, newPassword: string): Promise<boolean> => {
      setLoading(true);
      setError('');
      try {
        await netmindPost('/user/resetPassword', {
          ...baseRequestParams(), email, code, newPassword,
        });
        return true;
      } catch (e) {
        // Reached with an email + code + a CLIENT-VALIDATED password (the
        // ForgotPasswordCard checklist gates weak passwords before this call),
        // so an upstream rejection here is only a wrong/expired code OR
        // "email not registered". Both map to the SAME actionable generic —
        // echoing "email not registered" verbatim would re-open enumeration,
        // and a bad code is fixed the same way ("request a new one"). Transport
        // → connectionFailed. Real reason → funnel (this step's only trace).
        const message = e instanceof Error ? e.message : 'Failed to reset password';
        setError(
          i18n.t(
            e instanceof NetmindApiError
              ? 'pages.login.resetCodeInvalid'
              : 'pages.login.connectionFailed',
          ),
        );
        api.reportAuthFunnel('netmind_reset_password_failed', email, message);
        return false;
      } finally {
        setLoading(false);
      }
    },
    [],
  );

  useEffect(() => {
    // Browser popup path: auth.html postMessages the result to window.opener.
    // (Desktop uses the Rust bridge + poll set up in startOAuth instead.)
    // Any window can post here, and an accepted code signs the user in as whoever
    // it belongs to (login CSRF), so both the window and its origin must match.
    // `state` cannot be checked here: NetMind's backend mints it for the provider
    // redirect and the page first sees it in this message, with nothing to compare.
    // auth.html posts and closes itself in one tick, and a browser may deliver the
    // message after the window is gone, with a null source. That case still needs
    // our popup to be the one that closed, and the right origin.
    const onMessage = (e: MessageEvent) => {
      const popup = oauthPopupRef.current;
      if (!popup || e.origin !== accountsOrigin()) return;
      if (e.source !== popup && !(e.source === null && popup.closed)) return;
      if (e.data?.type === 'auth' && e.data.code && e.data.state) {
        void handleAuthCallback(e.data.code, e.data.state);
      }
    };
    window.addEventListener('message', onMessage);
    return () => {
      window.removeEventListener('message', onMessage);
      if (oauthPollRef.current !== null) {
        window.clearInterval(oauthPollRef.current);
        oauthPollRef.current = null;
      }
    };
  }, [handleAuthCallback]);

  return {
    loading, error, bindInfo, checking, cancel,
    emailLogin, startOAuth, handleAuthCallback, submitBind, closeBind,
    sendResetCode, resetPassword,
  };
}
