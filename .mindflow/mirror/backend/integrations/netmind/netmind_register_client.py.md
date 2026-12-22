---
code_file: backend/integrations/netmind/netmind_register_client.py
last_verified: 2026-12-22
stub: false
---

## 2026-12-22 — Power authentication

An HTTP failure with a success envelope is a transport error. Only explicit business refusals can advance password recovery under the anti-enumeration policy.

Treat arrays and missing success indicators as transport failures. Registration and login share response fixtures.

## 2026-12-22 — Power reCAPTCHA Enterprise

仅 registerUser 附带验证三字段，保留表单编码。拒绝非零 errcode，日志和错误提示脱敏上游回显的凭证。

# netmind_register_client.py — 自建注册页要的两个接口

## 为什么这两个调用走后端而不是浏览器

登录页确实是浏览器直连 NetMind 的,但注册是最需要中间有台服务器的地方:

- **`/register/sendCode` 会以我们的名义发邮件** —— 必须限流。而**写在页面里的限流不叫限流**。
- 上游的报错文案要能映射成用户看得懂、且能行动的东西。
- 不把上游域名暴露在页面的 network 面板里。

## base_url 绝不能写死

复用 `NETMIND_AUTH_API_URL` —— dev 是 `userauth.protago-dev.com`,prod 才是文档
里那个 `auth-api.netmind.ai`。写死等于 dev 上注册会去动生产账号系统。

## 密钥纪律(文档「注意事项」明确要求)

**密码和验证码绝不能进日志、埋点、错误上报。** 这里每一条日志只带 email;异常
类型只携带固定的错误类别。

**不要**在这里加一行「调试用」的 payload 日志 —— 把 HTTP 调用包在这个 client 里
而不是让调用方内联,唯一的理由就是这个。

## subscribeFlag 为什么传 1

`2` 是订阅 newsletter,`1` 是不订阅。表单只收三个字段,里面没有订阅勾选框 ——
那么替用户勾上就是他从没给过的同意。要改成 `2` 之前,先加勾选框。

## 密码规则在两边都校验

前端有一份实时清单是为了**反馈**,这里这份是**保证**。客户端校验从来不是保证。

## 2026-12-22 — Untrusted errors

Upstream messages can echo escaped or truncated credentials. Log only request metadata, status and fixed categories. Never include response snippets or exception text. Treat HTTP 408, 429 and 5xx as service errors. A refusal inside a 200 response still fails registration.

## 2026-12-22 — Power contract confirmation

Power requires ckType=1 alongside a fresh Enterprise proof. The application sets this constant directly and never accepts a caller-supplied override.
