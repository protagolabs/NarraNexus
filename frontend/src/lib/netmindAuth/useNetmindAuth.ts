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
import { isTauri, invokeTauri } from '@/lib/tauri';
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
  const attemptRef = useRef<string | null>(null);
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

  const { verify } = usePowerCaptcha('login');
  const signingIn = useRef(false);
  const abandonOAuth = useCallback(() => {
    oauthPopupRef.current = null;
    const id = attemptRef.current;
    attemptRef.current = null;
    if (id) void invokeTauri('cancel_netmind_oauth', { attemptId: id }).catch(() => {});
    if (oauthPollRef.current !== null) window.clearInterval(oauthPollRef.current);
    oauthPollRef.current = null;
  }, []);

  const emailLogin = useCallback(
    async (email: string, password: string) => {
      if (signingIn.current || bindInfo) return;
      signingIn.current = true;
      abandonOAuth();
      setLoading(true);
      setError('');
      let stage: 'verification' | 'credentials' | 'exchange' = 'verification';
      try {
        const proof = await verify();
        if (!proof) return; // cancelled
        stage = 'credentials';
        const signStr = generateRandomString();
        const data = await netmindPost<NetmindLoginPayload>('/user/emailLogin', {
          ...baseRequestParams(),
          email,
          password: encryptPassword(password, signStr),
          signStr,
          ...proof,
          ckType: 1, // Power requires Enterprise verification.
        });
        if (!data?.loginToken) throw new Error('Missing login token');
        stage = 'exchange';
        await exchange(data.loginToken);
      } catch (e) {
        if (stage === 'exchange') {
          setError(e instanceof Error ? e.message : 'Login failed');
          return;
        }
        const rejected = e instanceof NetmindApiError;
        const captcha = stage === 'verification' ||
          (rejected && /captcha|human verification/i.test(e.message));
        const category = captcha ? 'verification_failed' : rejected ? 'credentials_rejected' : 'connection_failed';
        setError(captcha ? `reCAPTCHA — ${i18n.t('common.retry')}` :
          i18n.t(rejected ? 'pages.login.invalidCredentials' : 'pages.login.connectionFailed'));
        // Only allowlisted categories leave the browser. An upstream message
        // can contain an escaped or partial copy of a password or proof.
        api.reportAuthFunnel('netmind_email_login_failed', email, category);
      } finally {
        signingIn.current = false;
        setLoading(false);
      }
    },
    [abandonOAuth, bindInfo, exchange, verify],
  );

  const startOAuth = useCallback((type: OAuthType) => {
    if (signingIn.current) return;
    abandonOAuth();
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
    // macOS 12.0 WKWebView provides getRandomValues but lacks randomUUID.
    let id: string;
    try {
      const bytes = crypto.getRandomValues(new Uint8Array(16));
      bytes[6] = (bytes[6] & 15) | 64;
      bytes[8] = (bytes[8] & 63) | 128;
      id = Array.from(bytes, (b, i) =>
        ([4, 6, 8, 10].includes(i) ? '-' : '') + b.toString(16).padStart(2, '0'),
      ).join('');
    } catch {
      setError(i18n.t('pages.login.connectionFailed'));
      return;
    }
    attemptRef.current = id;
    void invokeTauri('open_netmind_oauth', { url, attemptId: id }).then(() => {
      // Cancellation may have arrived before native window creation.
      if (attemptRef.current !== id) void invokeTauri('cancel_netmind_oauth', { attemptId: id }).catch(() => {});
    }).catch(() => {
      if (attemptRef.current !== id) return;
      abandonOAuth();
      setError(i18n.t('pages.login.connectionFailed'));
    });
    let elapsed = 0;
    const iv = window.setInterval(async () => {
      elapsed += 800;
      const raw = await invokeTauri<string | null>('take_netmind_oauth_result', { attemptId: id }).catch(() => null);
      if (oauthPollRef.current !== iv || attemptRef.current !== id) return;
      if (raw) {
        abandonOAuth();
        const msg = decodeOAuthPayload(raw);
        if (msg?.type === 'auth' && msg.code && msg.state) {
          void handleAuthCallbackRef.current?.(msg.code, msg.state);
        }
      } else if (elapsed >= 180000) {
        abandonOAuth();
      }
    }, 800);
    oauthPollRef.current = iv;
  }, [abandonOAuth]);

  const handleAuthCallback = useCallback(
    async (code: string, state: string) => {
      if (signingIn.current || bindInfo) return;
      signingIn.current = true;
      abandonOAuth();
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
        const message = e instanceof NetmindApiError ? 'request_rejected' : 'connection_failed';
        setError(i18n.t(e instanceof NetmindApiError ? 'pages.login.loginFailed' : 'pages.login.connectionFailed'));
        // Direct browser->NetMind call — report or the server never sees it.
        api.reportAuthFunnel('netmind_oauth_failed', undefined, message);
      } finally {
        signingIn.current = false;
        setLoading(false);
      }
    },
    [abandonOAuth, bindInfo, exchange],
  );
  // Keep the ref current so the desktop poll loop always calls the latest.
  handleAuthCallbackRef.current = handleAuthCallback;

  const submitBind = useCallback(
    async (extra: { email?: string; verifyCode?: string } = {}) => {
      if (!bindInfo || signingIn.current) return;
      signingIn.current = true;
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
        setError(i18n.t(e instanceof NetmindApiError ? 'pages.login.loginFailed' : 'pages.login.connectionFailed'));
      } finally {
        signingIn.current = false;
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
      const message = e instanceof NetmindApiError ? 'request_rejected' : 'connection_failed';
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
        // → connectionFailed. Safe category → funnel (this step's only trace).
        const message = e instanceof NetmindApiError ? 'request_rejected' : 'connection_failed';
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
    };
  }, [handleAuthCallback]);

  useEffect(() => abandonOAuth, [abandonOAuth]);

  return {
    loading, error, bindInfo, abandonOAuth,
    emailLogin, startOAuth, handleAuthCallback, submitBind, closeBind,
    sendResetCode, resetPassword,
  };
}
