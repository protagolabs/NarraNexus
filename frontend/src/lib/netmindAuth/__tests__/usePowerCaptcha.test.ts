import { act, renderHook } from '@testing-library/react';
import { expect, test, vi } from 'vitest';
import { usePowerCaptcha } from '../usePowerCaptcha';

const trigger = () => document.querySelector<HTMLButtonElement>('.g-recaptcha')!;

test('only the current enabled binding can submit, once, with the matching action and key', async () => {
  const { result } = renderHook(() => usePowerCaptcha('login'));
  const start = () => {
    let pending!: ReturnType<typeof result.current.verify>;
    act(() => { pending = result.current.verify(); });
    return pending;
  };
  const first = start();
  const old = trigger();
  const late = Reflect.get(window, old.dataset.callback!);
  expect(old.disabled).toBe(true);
  expect(old.dataset.action).toBe('login');
  await expect(start()).resolves.toBeNull();
  await act(async () => result.current.cancel());
  await expect(first).resolves.toBeNull();

  const next = start();
  const button = trigger();
  expect(button).not.toBe(old);
  const callback = Reflect.get(window, button.dataset.callback!);
  button.onclick = () => {
    late('stale');
    callback('new');
    callback('duplicate');
  };
  await act(async () => { button.disabled = false; });
  await expect(next).resolves.toEqual({
    recaptchaAction: 'login', recaptchaKey: button.dataset.sitekey, recaptchaToken: 'new',
  });
  expect(trigger()).toBeNull();
});

test('load failure, timeout and unmount release the binding without a proof', async () => {
  vi.useFakeTimers();
  try {
    const { result, unmount } = renderHook(() => usePowerCaptcha('register'));
    for (const failure of ['error', 'timeout', 'unmount']) {
      await act(async () => {
        const pending = result.current.verify();
        if (failure === 'error') {
          document.querySelector('script[src*="/recaptcha/enterprise.js"]')!
            .dispatchEvent(new Event('error'));
        } else if (failure === 'timeout') {
          vi.advanceTimersByTime(15_000);
        } else {
          unmount();
        }
        await expect(pending).resolves.toBeNull();
        expect(trigger()).toBeNull();
      });
    }
  } finally {
    vi.useRealTimers();
  }
});
