import { act, renderHook, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, test, vi } from 'vitest';
import { useNetmindAuth } from '../useNetmindAuth';
import { NetmindApiError } from '../request';
import { getNetmindConfig } from '@/lib/runtimeConfig';

const verifyLogin = vi.fn(async () => ({
  recaptchaAction: 'login', recaptchaToken: 'proof', recaptchaKey: 'key',
}));
vi.mock('../usePowerCaptcha', () => ({
  usePowerCaptcha: () => ({ verify: verifyLogin }),
}));

const netmindPost = vi.fn();
// Keep the real NetmindApiError (the hook does `instanceof`); override the call.
vi.mock('../request', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../request')>()),
  netmindPost: (...a: unknown[]) => netmindPost(...a),
}));
const netmindLogin = vi.fn();
const reportAuthFunnel = vi.fn();
vi.mock('@/lib/api', () => ({ api: {
  netmindLogin: (...a: unknown[]) => netmindLogin(...a),
  reportAuthFunnel: (...a: unknown[]) => reportAuthFunnel(...a),
} }));

afterEach(() => {
  netmindPost.mockReset();
  netmindLogin.mockReset();
  reportAuthFunnel.mockReset();
});

describe('useNetmindAuth.emailLogin', () => {
  test('encrypts, calls emailLogin, then exchanges loginToken via backend', async () => {
    netmindPost.mockResolvedValue({ loginToken: 'nm-tok', user: { userSystemCode: 'c', email: 'a@b' } });
    netmindLogin.mockResolvedValue({ success: true, user_id: 'c', token: 'jwt' });
    const onSuccess = vi.fn();
    const { result } = renderHook(() => useNetmindAuth({ onSuccess }));

    await act(async () => { await result.current.emailLogin('a@b.com', 'pw'); });

    expect(netmindPost).toHaveBeenCalledWith('/user/emailLogin', expect.objectContaining({
      email: 'a@b.com', recaptchaAction: 'login', recaptchaToken: 'proof', recaptchaKey: 'key',
    }));
    expect(netmindPost.mock.calls[0][1]).toHaveProperty('ckType', 1);
    expect(netmindLogin).toHaveBeenCalledWith('nm-tok', undefined);
    expect(onSuccess).toHaveBeenCalledWith(expect.objectContaining({ success: true }), 'nm-tok');
  });

  test('surfaces emailLogin failure as a generic (non-enumerating) error state', async () => {
    // A real upstream rejection (NetmindApiError) is what gets masked.
    netmindPost.mockRejectedValue(new NetmindApiError('Invalid password'));
    const { result } = renderHook(() => useNetmindAuth());
    await act(async () => { await result.current.emailLogin('a@b.com', 'bad'); });
    // The upstream message is MASKED to prevent account enumeration
    // (see useNetmindAuth.emailLogin.test.ts); some error is still shown.
    expect(result.current.error).toBeTruthy();
    expect(result.current.error).not.toMatch(/invalid password/i);
    expect(netmindLogin).not.toHaveBeenCalled();
    // The browser->NetMind failure must be reported server-side — this call
    // is the only trace the funnel gets (Base recvre9LlfwXAP).
    expect(reportAuthFunnel).toHaveBeenCalledWith(
      'netmind_email_login_failed', 'a@b.com', 'credentials_rejected',
    );
  });

  test('a successful login reports nothing', async () => {
    netmindPost.mockResolvedValue({ loginToken: 'nm-tok' });
    netmindLogin.mockResolvedValue({ success: true });
    const { result } = renderHook(() => useNetmindAuth());
    await act(async () => { await result.current.emailLogin('a@b.com', 'pw'); });
    expect(reportAuthFunnel).not.toHaveBeenCalled();
  });

  test('a backend token-exchange failure surfaces the error but does NOT report', async () => {
    // The exchange hits OUR backend, which already logs the failure as
    // [login-funnel] — a client report would double-count it under the
    // wrong label (the NetMind step succeeded).
    netmindPost.mockResolvedValue({ loginToken: 'nm-tok' });
    netmindLogin.mockRejectedValue(new Error('exchange blew up'));
    const { result } = renderHook(() => useNetmindAuth());
    await act(async () => { await result.current.emailLogin('a@b.com', 'pw'); });
    expect(result.current.error).toBe('exchange blew up');
    expect(reportAuthFunnel).not.toHaveBeenCalled();
    expect(result.current.loading).toBe(false);
  });
});

describe('useNetmindAuth.handleAuthCallback reporting split', () => {
  test('a NetMind-direct callback rejection reports netmind_oauth_failed', async () => {
    // An upstream rejection (NetmindApiError) gets a fixed message; a transport
    // failure would show connectionFailed. Both still report to the funnel.
    netmindPost.mockRejectedValue(new NetmindApiError('oauth upstream down'));
    const { result } = renderHook(() => useNetmindAuth());
    await act(async () => { await result.current.handleAuthCallback('code', 'state'); });
    expect(result.current.error).not.toBe('oauth upstream down');
    expect(reportAuthFunnel).toHaveBeenCalledWith(
      'netmind_oauth_failed', undefined, 'request_rejected',
    );
  });

  test('a backend exchange failure after OAuth surfaces the error but does NOT report', async () => {
    // Same split as emailLogin: the NetMind step succeeded; the exchange
    // failure is already server-logged (Base recvre9LlfwXAP's "came back
    // from OAuth but token exchange died" bucket must not be mislabeled).
    netmindPost.mockResolvedValue({ loginToken: 'nm-tok' });
    netmindLogin.mockRejectedValue(new Error('exchange down'));
    const { result } = renderHook(() => useNetmindAuth());
    await act(async () => { await result.current.handleAuthCallback('code', 'state'); });
    expect(result.current.error).toBe('exchange down');
    expect(reportAuthFunnel).not.toHaveBeenCalled();
    expect(result.current.loading).toBe(false);
  });
});

describe('useNetmindAuth password reset', () => {
  test('sendResetCode posts to /register/sendCode with type=2 (forgot-password)', async () => {
    netmindPost.mockResolvedValue({});
    const { result } = renderHook(() => useNetmindAuth());
    await act(async () => { await result.current.sendResetCode('a@b.com'); });
    expect(netmindPost).toHaveBeenCalledWith('/register/sendCode', expect.objectContaining({
      email: 'a@b.com', type: 2,
    }));
  });

  test('resetPassword posts email+code+newPassword to /user/resetPassword', async () => {
    netmindPost.mockResolvedValue({});
    const { result } = renderHook(() => useNetmindAuth());
    await act(async () => {
      await result.current.resetPassword('a@b.com', '123456', 'NewPw1234');
    });
    expect(netmindPost).toHaveBeenCalledWith('/user/resetPassword', expect.objectContaining({
      email: 'a@b.com', code: '123456', newPassword: 'NewPw1234',
    }));
  });

  test('resetPassword masks an upstream rejection to one generic message (no enumeration)', async () => {
    // "Invalid code" and "email not registered" both map to the same generic —
    // echoing the latter verbatim would re-open the enumeration this flow closes.
    netmindPost.mockRejectedValue(new NetmindApiError('email not registered'));
    const { result } = renderHook(() => useNetmindAuth());
    await act(async () => {
      await result.current.resetPassword('a@b.com', 'bad', 'NewPw1234');
    });
    expect(result.current.error).not.toMatch(/not registered/i);
    expect(result.current.error).toMatch(/pages\.login\.resetCodeInvalid|invalid or has expired/i);
    // The category is this step's only server-side trace.
    expect(reportAuthFunnel).toHaveBeenCalledWith(
      'netmind_reset_password_failed', 'a@b.com', 'request_rejected',
    );
  });

  test('resetPassword transport failure shows connectionFailed, not bare English', async () => {
    netmindPost.mockRejectedValue(new Error('Failed to fetch'));
    const { result } = renderHook(() => useNetmindAuth());
    await act(async () => {
      await result.current.resetPassword('a@b.com', '123456', 'NewPw1234');
    });
    expect(result.current.error).toMatch(/pages\.login\.connectionFailed|connection failed/i);
    expect(result.current.error).not.toMatch(/failed to fetch/i);
  });

  test('sendResetCode advances (returns true) on an upstream rejection — no boolean enumeration', async () => {
    netmindPost.mockRejectedValue(new NetmindApiError('email not registered'));
    const { result } = renderHook(() => useNetmindAuth());
    let advanced: boolean | undefined;
    await act(async () => { advanced = await result.current.sendResetCode('probe@x.com'); });
    // Registered vs not-registered must look identical: advance either way, no error.
    expect(advanced).toBe(true);
    expect(result.current.error).toBe('');
    // Only the safe category reaches the funnel.
    expect(reportAuthFunnel).toHaveBeenCalledWith(
      'netmind_reset_code_failed', 'probe@x.com', 'request_rejected',
    );
  });

  test('sendResetCode stops (returns false) only on a transport failure', async () => {
    netmindPost.mockRejectedValue(new Error('Failed to fetch'));
    const { result } = renderHook(() => useNetmindAuth());
    let advanced: boolean | undefined;
    await act(async () => { advanced = await result.current.sendResetCode('a@b.com'); });
    expect(advanced).toBe(false);
    expect(result.current.error).toMatch(/pages\.login\.connectionFailed|connection failed/i);
  });
});

describe('useNetmindAuth OAuth callback', () => {
  test('loginToken in callback exchanges via backend', async () => {
    netmindPost.mockResolvedValue({ loginToken: 'oauth-tok', user: { userSystemCode: 'c' } });
    netmindLogin.mockResolvedValue({ success: true, token: 'jwt' });
    const onSuccess = vi.fn();
    const { result } = renderHook(() => useNetmindAuth({ onSuccess }));
    await act(async () => { await result.current.handleAuthCallback('code', 'state'); });
    expect(netmindLogin).toHaveBeenCalledWith('oauth-tok', undefined);
  });

  test('no loginToken → exposes bind info', async () => {
    netmindPost.mockResolvedValue({ bandType: 2, identifyCode: 'idc', thirdEmail: 'x@y' });
    const { result } = renderHook(() => useNetmindAuth());
    await act(async () => { await result.current.handleAuthCallback('code', 'state'); });
    expect(result.current.bindInfo).toMatchObject({ bandType: 2, identifyCode: 'idc' });
  });

});

describe('useNetmindAuth OAuth popup message', () => {
  const AUTH = { type: 'auth', code: 'c', state: 's' };
  const accounts = () => new URL(getNetmindConfig().accountsUrl).origin;
  const frames: HTMLIFrameElement[] = [];

  // Real window objects: MessageEvent only accepts a real source.
  function realWindow(): Window {
    const frame = document.createElement('iframe');
    document.body.appendChild(frame);
    frames.push(frame);
    return frame.contentWindow as Window;
  }

  function setup() {
    netmindPost.mockResolvedValue({ loginToken: 'msg-tok', user: { userSystemCode: 'c' } });
    netmindLogin.mockResolvedValue({ success: true, token: 'jwt' });
    const popup = realWindow();
    const open = vi.spyOn(window, 'open').mockReturnValue(popup);
    const { result } = renderHook(() => useNetmindAuth());
    return { popup, open, result };
  }

  test('starting email invalidates the open OAuth popup even if verification fails', async () => {
    const { popup, result } = setup();
    act(() => result.current.startOAuth('GOOGLE'));
    verifyLogin.mockRejectedValueOnce(new Error('unavailable'));
    await act(async () => { await result.current.emailLogin('a@b.com', 'pw'); });
    await post({ origin: accounts(), source: popup, data: AUTH });
    expect(netmindPost).not.toHaveBeenCalled();
    expect(result.current.loading).toBe(false);
    await act(async () => { await result.current.emailLogin('a@b.com', 'pw'); });
    expect(netmindLogin).toHaveBeenCalledTimes(1);
  });

  async function post(init: MessageEventInit) {
    await act(async () => {
      window.dispatchEvent(new MessageEvent('message', init));
      await Promise.resolve();
      await Promise.resolve();
    });
  }

  afterEach(() => {
    vi.restoreAllMocks();
    frames.splice(0).forEach((f) => f.remove());
  });

  function fakePopup(closed: boolean): Window {
    netmindPost.mockResolvedValue({ loginToken: 'msg-tok', user: { userSystemCode: 'c' } });
    netmindLogin.mockResolvedValue({ success: true, token: 'jwt' });
    return { closed } as unknown as Window;
  }

  test('a null source counts only once our popup has closed', async () => {
    const popup = fakePopup(true);
    vi.spyOn(window, 'open').mockReturnValue(popup);
    const { result } = renderHook(() => useNetmindAuth());
    act(() => result.current.startOAuth('GOOGLE'));
    await post({ data: AUTH, origin: accounts(), source: null });
    expect(netmindPost).toHaveBeenCalled();
  });

  test('a null source with the popup still open is ignored', async () => {
    const popup = fakePopup(false);
    vi.spyOn(window, 'open').mockReturnValue(popup);
    const { result } = renderHook(() => useNetmindAuth());
    act(() => result.current.startOAuth('GOOGLE'));
    netmindPost.mockClear();
    await post({ data: AUTH, origin: accounts(), source: null });
    expect(netmindPost).not.toHaveBeenCalled();
  });

  test('a null source from another origin is ignored', async () => {
    const popup = fakePopup(true);
    vi.spyOn(window, 'open').mockReturnValue(popup);
    const { result } = renderHook(() => useNetmindAuth());
    act(() => result.current.startOAuth('GOOGLE'));
    netmindPost.mockClear();
    await post({ data: AUTH, origin: 'https://evil.example', source: null });
    expect(netmindPost).not.toHaveBeenCalled();
  });

  test('the popup this page opened, from the accounts origin, drives the callback', async () => {
    const { popup, open, result } = setup();
    act(() => result.current.startOAuth('GOOGLE'));
    expect(open).toHaveBeenCalledTimes(1);
    await post({ data: AUTH, origin: accounts(), source: popup });
    await waitFor(() => expect(netmindLogin).toHaveBeenCalledWith('msg-tok', undefined));
  });

  test('a message from the wrong origin is ignored', async () => {
    const { popup, result } = setup();
    act(() => result.current.startOAuth('GOOGLE'));
    await post({ data: AUTH, origin: 'https://evil.example', source: popup });
    expect(netmindPost).not.toHaveBeenCalled();
  });

  test('a message from another window is ignored, even with the right origin', async () => {
    const { result } = setup();
    act(() => result.current.startOAuth('GOOGLE'));
    await post({ data: AUTH, origin: accounts(), source: realWindow() });
    expect(netmindPost).not.toHaveBeenCalled();
  });

  test('a message with no source is ignored', async () => {
    const { result } = setup();
    act(() => result.current.startOAuth('GOOGLE'));
    await post({ data: AUTH, origin: accounts() });
    expect(netmindPost).not.toHaveBeenCalled();
  });

  test('nothing is accepted before a popup was opened', async () => {
    const { popup } = setup();
    await post({ data: AUTH, origin: accounts(), source: popup });
    expect(netmindPost).not.toHaveBeenCalled();
  });

  test('a blocked popup leaves nothing to accept', async () => {
    const { popup, open, result } = setup();
    open.mockReturnValue(null);
    act(() => result.current.startOAuth('GOOGLE'));
    await post({ data: AUTH, origin: accounts(), source: popup });
    expect(netmindPost).not.toHaveBeenCalled();
  });
});

describe('useNetmindAuth.submitBind', () => {
  test('bandType===1 uses extra.email and extra.verifyCode, then exchanges', async () => {
    netmindPost
      .mockResolvedValueOnce({ bandType: 1, identifyCode: 'idc' })
      .mockResolvedValueOnce({ loginToken: 'bind-tok', user: { userSystemCode: 'c' } });
    netmindLogin.mockResolvedValue({ success: true, token: 'jwt' });
    const { result } = renderHook(() => useNetmindAuth());
    await act(async () => { await result.current.handleAuthCallback('code', 'state'); });
    await act(async () => { await result.current.submitBind({ email: 'e@x', verifyCode: '123' }); });
    const bindCallBody = netmindPost.mock.calls[1][1] as Record<string, unknown>;
    expect(bindCallBody).toMatchObject({ email: 'e@x', verifyCode: '123' });
    expect(netmindLogin).toHaveBeenCalledWith('bind-tok', undefined);
  });

  test('bandType===3 uses canBandEmail, omits verifyCode, then exchanges', async () => {
    netmindPost
      .mockResolvedValueOnce({ bandType: 3, identifyCode: 'idc', canBandEmail: 'me@x' })
      .mockResolvedValueOnce({ loginToken: 'bind-tok-3', user: { userSystemCode: 'c' } });
    netmindLogin.mockResolvedValue({ success: true, token: 'jwt' });
    const { result } = renderHook(() => useNetmindAuth());
    await act(async () => { await result.current.handleAuthCallback('code', 'state'); });
    await act(async () => { await result.current.submitBind(); });
    const bindCallBody = netmindPost.mock.calls[1][1] as Record<string, unknown>;
    expect(bindCallBody).toMatchObject({ email: 'me@x' });
    expect(bindCallBody).not.toHaveProperty('verifyCode');
    expect(netmindLogin).toHaveBeenCalledWith('bind-tok-3', undefined);
  });
});

test.each([[404, { success: true }], [400, { errcode: 0 }]] as const)(
  'reset code never advances on contradictory HTTP %i success', async (status, body) => {
    const actual = await vi.importActual<typeof import('../request')>('../request');
    netmindPost.mockImplementationOnce(actual.netmindPost);
    const fetch = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify(body), { status }));
    try {
      const { result } = renderHook(() => useNetmindAuth());
      await act(async () => {
        expect(await result.current.sendResetCode('a@b.com')).toBe(false);
      });
      expect(fetch).toHaveBeenCalled();
      expect(reportAuthFunnel).toHaveBeenCalledWith('netmind_reset_code_failed', 'a@b.com', 'connection_failed');
    } finally {
      fetch.mockRestore();
    }
  },
);

test('desktop attempts stay distinct without randomUUID and RNG failure is recoverable', async () => {
  const invoke = vi.fn().mockResolvedValue(null);
  const getRandomValues = vi.fn(crypto.getRandomValues.bind(crypto));
  vi.stubGlobal('crypto', { getRandomValues });
  window.__TAURI_INTERNALS__ = { invoke };
  vi.useFakeTimers();
  try {
    const { result, unmount } = renderHook(() => useNetmindAuth());
    await act(async () => { result.current.startOAuth('GOOGLE'); });
    const first = invoke.mock.calls[0][1].attemptId;
    expect(first).toMatch(/^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/);
    await act(async () => { result.current.startOAuth('GOOGLE'); });
    const second = invoke.mock.calls.filter(([cmd]) => cmd === 'open_netmind_oauth')[1][1].attemptId;
    expect(second).not.toBe(first);
    expect(invoke).toHaveBeenCalledWith('cancel_netmind_oauth', { attemptId: first });
    await act(async () => { await vi.advanceTimersByTimeAsync(800); });
    expect(invoke).toHaveBeenLastCalledWith('take_netmind_oauth_result', { attemptId: second });
    getRandomValues.mockImplementationOnce(() => { throw new Error('unavailable'); });
    act(() => result.current.startOAuth('GOOGLE'));
    expect(result.current.error).toBeTruthy();
    expect(invoke).toHaveBeenLastCalledWith('cancel_netmind_oauth', { attemptId: second });
    unmount();
  } finally {
    delete window.__TAURI_INTERNALS__;
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});
