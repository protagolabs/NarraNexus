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
- Gemini 每分钟限流（按 Google 文档里的错误形状由假 provider 发出，以 OpenAI 的余额耗尽原句开头、带 retry-in 文字和 RetryInfo，
  没有 Retry-After 头）：分类为限流、重试（抖动退避）；平台仍判余额耗尽——「两层有意不同」单独一条测试；附带「retry in」的预算
  耗尽（对抗行）仍是 billing。
- 平台判定（`_PLATFORM_VERDICTS`）：loop 判定变了的每一行加上余额耗尽行，断言 self-serviceable 原因、熔断类别、job 是否暂停，
  在 litellm 默认传输下与 dev 的分类器相同（模块级 autouse fixture 去掉 `DISABLE_AIOHTTP_TRANSPORT`、把
  `litellm.disable_aiohttp_transport` 置 False 并清客户端缓存，结束后还原）。另钉：默认传输下每个 402 的错误文本都带规范的
  「402 Payment Required」；httpx 传输下 openai 路由的 402 保留服务器自己的 phrase，按设计判余额耗尽（与 dev 不同，有意）；
  裸 `billing_error` 类型按设计判余额耗尽。
- 每个 out-of-credit 标记都逐字写在测试里：默认路径下逐个命中，并且与 failure.py 两组标记集合完全一致——删掉一个标记会变红。
- 假 provider 不在含 401/402/403/429/502/503/504 的端口上监听：端口进了错误文本，而熔断器的瞬时标记、job 的 401 标记、failure.py
  的 403 组合是裸三位数子串，随机端口曾让 BUSINESS 行偶发变成 TRANSIENT（有测试喂坏端口验证会被拒）。
- 流中途断开被重试：断言消费方收到的 delta 序列（含断掉那次的片段——已知限制，平台持久化的独白同样重复）和干净的 ledger 消息。
- 假 provider 线程内任何异常都回一个点名原因的 500，未知 mode 立刻、可读地失败（有测试）。
- 5xx 带 `retry-after: 120`（超上限）→ 忽略提示、按退避重试；5xx 带 `retry-after: 5` → 等 5s。
- 夹具自检：断流那行确实是 `MidStreamFallbackError`、Anthropic 403 确实是 `APIConnectionError`——litellm 升级改了映射时先红在这里，
  而不是让表里的行悄悄不再证明它声称的东西。
- 真 429 的 `Retry-After: 7` 决定等待时长。
- 生产装配：`LoopAssembly` 默认的 `StepRetry` 接的是本 turn 的 cancel——已按 Stop 时 30s 的 Retry-After 立刻返回。
- loop 级：脚本化 model 依次抛出这些真异常，生产 `StepRetry`（`rng` 置 0、`sleep` 虚拟化）——流中途断开被重试后正常收工；余额耗尽的
  429 只请求一次、落成 billing_error；30s 等待中途取消 → 只发过一个请求、虚拟只睡 0.2s、INTERRUPTED 收工、无错误事件；
  Retry-After 120（超上限）→ 不重试、不睡、落成 rate_limit；Retry-After 30 → 睡满 30 后重试成功。
