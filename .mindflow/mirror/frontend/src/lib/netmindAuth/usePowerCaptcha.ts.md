---
code_file: frontend/src/lib/netmindAuth/usePowerCaptcha.ts
last_verified: 2026-12-22
stub: false
---

## 2026-12-22 — Native reservation

Request a native reservation before registering listeners. The application process owns ordering across page reloads. Only an affirmative installation response enables the shortcut hint.

## 2026-12-22 — Verification menu ownership

Each desktop attempt has a monotonically increasing generation assigned before asynchronous listener registration. Form recovery never waits for native IPC. A failed menu cleanup produces a fixed console warning. The browser regression test delays both installation and removal across immediate retries.

## 2026-12-22 — Verification shortcuts

The macOS host handles Command+Period to cancel and Command+Shift+Period to focus the visible cancel button even when the provider frame owns keyboard focus. Per-attempt event names and disposal isolate retries. The DOM Escape path covers the outer and hosted documents only. Run tests/e2e/power_challenge_keyboard.py against a built frontend with Playwright to check nested frame focus using a simulated native bridge.

## 2026-12-22 — Power authentication

On WebViews without showModal, use an explicit overlay with focus containment, temporary aria-hidden for siblings and a capture-phase Escape handler. The hosted document can also cancel through its private channel.

The verification iframe and focused cancel button share a native modal dialog. Escape and explicit cancellation release the frame. Restore focus after the form is enabled again. The low-score test key is localhost-only.

## 2026-12-22 — Power verification review

Each submission owns an iframe and a single MessageChannel. The target origin is exact. The desktop uses a hosted HTTPS page without local bridge access. Dropping the frame destroys the entire SDK context on completion, timeout, cancellation or unmount. Blank keys fall through from config.js (powerRecaptchaSiteKey) to Vite and then the shared public default. The runtime injection is provided by deploy PR #100.

## 2026-12-22 — Power reCAPTCHA Enterprise

验证按提交加载。Google 解除策略按钮禁用后才能触发挑战。每轮独立回调，加载上限 15 秒，挑战上限 120 秒。取消、卸载和超时都释放本轮绑定，迟到的结果不能授权下一次登录。

默认使用 Power 常规公开 Site Key。可在前端构建时用 VITE_POWER_RECAPTCHA_SITE_KEY 覆盖。专用挑战测试 Key 仅供获授权的非生产环境使用。Power 负责核对域名、动作、Key 和一次性 token。上线前用获授权的页面域名联调正常验证、图片挑战、重试、错误凭证拒绝和固定 ckType=1 的请求。桌面 WebView 和本地域名需要独立确认。
