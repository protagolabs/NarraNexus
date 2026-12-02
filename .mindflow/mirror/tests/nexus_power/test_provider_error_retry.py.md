---
code_file: tests/nexus_power/test_provider_error_retry.py
last_verified: 2026-12-02
stub: false
---

# tests/provider_error_retry — 真 litellm 异常的分类与重试

为什么单独一个文件：分类表要对着 litellm **自己抛出来的**异常验，而不是测试里手搓的同名类——子类关系、包装链、
`status_code` 是不是合成的、响应头挂在哪，这些只有真跑一遍才知道（Anthropic 路由的 402/403/422 被包成
`APIConnectionError(status_code=500)` 就是这么发现的）。

做法：一个原始 socket 假 provider，按 URL 路径里的 mode 回 HTTP 错误（provider 形状的 body）、在响应前 RST、或流出几段
delta 后 RST；生产的 `LiteLLMModelClient` + `LitellmClient`（num_retries=0）对它跑 openai / anthropic 两条路由。测状态码表的
行故意用中性消息，保证不是消息标记替它分的类。OpenAI 路由的 422 不在表里：litellm 1.94 返回 None 流而不是抛异常，没有
provider 异常可分。

- 分类表：每行断言 (error_type, retryable)，重试行与不重试行都有；另有一组真实措辞（Gemini 两种限流、OpenAI TPM、网关并发上限、
  OpenRouter 免费档 → 限流重试；网关 `ExceededBudget` / 「Budget has been exceeded!」、DeepSeek 402、Anthropic 余额过低、
  NetMind「balance not enough」、不带码的 OpenAI 配额原文 → billing 不重试）。
- 两层一致：同一组措辞，平台 `classify_self_serviceable` 是否判 out-of-credit 与分类器结论相同——两层读的是同一份标记。
- Gemini 每分钟限流（按 Google 文档里的错误形状由假 provider 发出，以 OpenAI 的余额耗尽原句开头、带 retry-in 文字和 RetryInfo）：
  一行记录**现状**——两层都判余额耗尽、不重试（与 dev 的平台结果相同，分开它待 Owner 决定）；平台侧调用方对真实渲染出的消息
  （self-serviceable、熔断类别、job 无额度暂停）与带码 / 不带提示的 OpenAI 余额耗尽给出同样的 out-of-credit 结论。
- 5xx 带 `retry-after: 120`（超上限）→ 忽略提示、按退避重试；5xx 带 `retry-after: 5` → 等 5s。
- 夹具自检：断流那行确实是 `MidStreamFallbackError`、Anthropic 403 确实是 `APIConnectionError`——litellm 升级改了映射时先红在这里，
  而不是让表里的行悄悄不再证明它声称的东西。
- 真 429 的 `Retry-After: 7` 决定等待时长。
- 生产装配：`LoopAssembly` 默认的 `StepRetry` 接的是本 turn 的 cancel——已按 Stop 时 30s 的 Retry-After 立刻返回。
- loop 级：脚本化 model 依次抛出这些真异常，生产 `StepRetry`（`rng` 置 0、`sleep` 虚拟化）——流中途断开被重试后正常收工；余额耗尽的
  429 只请求一次、落成 billing_error；30s 等待中途取消 → 只发过一个请求、虚拟只睡 0.2s、INTERRUPTED 收工、无错误事件；
  Retry-After 120（超上限）→ 不重试、不睡、落成 rate_limit；Retry-After 30 → 睡满 30 后重试成功。
