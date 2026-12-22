import { desktopCaptchaOrigin } from '../../runtimeConfig';
import { act, renderHook } from '@testing-library/react';
import { afterEach, expect, test, vi } from 'vitest';
import { powerSiteKey, usePowerCaptcha } from '../usePowerCaptcha';

const trigger = () => document.querySelector<HTMLIFrameElement>('iframe[title="reCAPTCHA"]')!;

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  delete window.__NARRANEXUS_CONFIG__;
});

test('public runtime override wins, blank settings fall through to build or standard key', () => {
  const standard = powerSiteKey();
  vi.stubEnv('VITE_POWER_RECAPTCHA_SITE_KEY', 'build');
  window.__NARRANEXUS_CONFIG__ = { powerRecaptchaSiteKey: ' runtime ' };
  expect(powerSiteKey()).toBe('runtime');
  window.__NARRANEXUS_CONFIG__.powerRecaptchaSiteKey = ' ';
  expect(powerSiteKey()).toBe('build');
  vi.stubEnv('VITE_POWER_RECAPTCHA_SITE_KEY', '  ');
  expect(powerSiteKey()).toBe(standard);
});

function setup() {
  const ports: MessagePort[] = [];
  vi.stubGlobal('MessageChannel', class {
    port1 = { close: vi.fn() };
    port2 = { close: vi.fn() };
    constructor() { ports.push(this.port1 as unknown as MessagePort); }
  });
  const { result, unmount } = renderHook(() => usePowerCaptcha('login'));
  function start() {
    let pending!: ReturnType<typeof result.current.verify>;
    act(() => { pending = result.current.verify(); });
    const frame = trigger();
    const post = vi.spyOn(frame.contentWindow!, 'postMessage').mockImplementation(() => {});
    frame.dispatchEvent(new Event('load'));
    const port = ports.at(-1)!;
    const send = (phase: string, token?: string) =>
      port.onmessage!(new MessageEvent('message', { data: { phase, token } }));
    return { pending, frame, send, post };
  }
  return { result, start, unmount };
}

test('only the current frame port can submit once, including after an active cancellation', async () => {
  const { result, start } = setup();
  const first = start();
  expect(first.post).toHaveBeenCalledWith({ action: 'login', siteKey: powerSiteKey() },
    location.origin, expect.any(Array));
  first.send('checking');
  await expect(result.current.verify()).resolves.toBeNull();
  await act(async () => { first.frame.closest('dialog')!.querySelector('button')!.click(); });
  await expect(first.pending).resolves.toBeNull();
  expect(first.frame.isConnected).toBe(false);
  const next = start();
  await act(async () => {
    first.send('verified', 'stale');
    next.send('checking');
    next.send('verified', 'new');
    next.send('verified', 'duplicate');
  });
  await expect(next.pending).resolves.toEqual({
    recaptchaAction: 'login', recaptchaKey: powerSiteKey(), recaptchaToken: 'new',
  });
  expect(trigger()).toBeNull();
});

test.each(['load', 'early', 'timeout', 'failed', 'unmount'])('cleans up on %s', async failure => {
  vi.useFakeTimers();
  const { start, unmount } = setup();
  const { pending, send } = start();
  await act(async () => {
    if (failure === 'load') vi.advanceTimersByTime(15_000);
    else if (failure === 'early') send('verified', 'premature');
    else {
      send('checking');
      if (failure === 'timeout') vi.advanceTimersByTime(120_000);
      else if (failure === 'failed') send('failed');
      else unmount();
    }
    if (failure === 'unmount') await expect(pending).resolves.toBeNull();
    else await expect(pending).rejects.toThrow(['load', 'early'].includes(failure) ? 'unavailable' : failure);
  });
  expect(trigger()).toBeNull();
});

test('desktop verification is independent from Power aliases and paths', () => {
  vi.stubEnv('VITE_NETMIND_AUTH_API', 'https://alias.example.com/v2');
  vi.stubEnv('VITE_POWER_RECAPTCHA_ORIGIN', '');
  expect(desktopCaptchaOrigin()).toBe('https://agent.narra.nexus');
  vi.stubEnv('VITE_POWER_RECAPTCHA_ORIGIN', 'https://dev-agent.narra.nexus/');
  expect(desktopCaptchaOrigin()).toBe('https://dev-agent.narra.nexus');
  for (const invalid of ['http://example.com', 'https://example.com/v2', 'https://user@example.com']) {
    vi.stubEnv('VITE_POWER_RECAPTCHA_ORIGIN', invalid);
    expect(desktopCaptchaOrigin).toThrow();
  }
});

test('the native cancel event releases the modal and its active attempt', async () => {
  const { start } = setup();
  const { frame, pending } = start();
  const dialog = frame.closest('dialog')!;
  expect(document.activeElement).toBe(dialog.querySelector('button'));
  dialog.dispatchEvent(new Event('cancel'));
  await expect(pending).resolves.toBeNull();
  expect(dialog.isConnected).toBe(false);
});

test('legacy WebView keeps focus inside and restores the background on Escape', async () => {
  const previous = document.createElement('button');
  previous.setAttribute('aria-hidden', 'false');
  document.body.append(previous);
  previous.focus();
  const { start } = setup();
  const { pending, frame } = start();
  const dialog = frame.closest('dialog')!;
  expect(dialog.getAttribute('aria-modal')).toBe('true');
  expect(previous.getAttribute('aria-hidden')).toBe('true');
  previous.focus();
  expect(document.activeElement).toBe(dialog.querySelector('button'));
  document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
  await expect(pending).resolves.toBeNull();
  expect(previous.getAttribute('aria-hidden')).toBe('false');
  expect(dialog.isConnected).toBe(false);
  await vi.waitFor(() => expect(document.activeElement).toBe(previous));
  previous.remove();
});
