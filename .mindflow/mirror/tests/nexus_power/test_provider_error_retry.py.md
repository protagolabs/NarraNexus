---
code_file: tests/nexus_power/test_provider_error_retry.py
last_verified: 2026-12-03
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
- 假 provider 监听任意空闲回环端口（`_bind_loopback`）。端口会进错误文本，但曾按数字子串读状态码的四处规则（熔断器 TRANSIENT 码、
  job 的 401、response_processor 的 401 组合、failure.py 的 403 组合）现在按整数状态码匹配（failure.py `mentions_http_status` /
  `HttpStatus`）；`is_credential_error` 的 401/403 本来就有边界，`"402 payment"` 端口构不成——端口里的数字不再影响判定；#459 时「不在含状态数字的端口上监听」的规避已删除。
  `test_a_status_digit_inside_the_provider_port_flips_no_platform_verdict` 用 `status_digit_port`（端口含 401 / 402 / 403 / 504
  各一）起假 provider，400、`400-words`（正文带 401 / 403 组合的配对词 "invalid"、"permission denied"）、409 三种回答落 BUSINESS
  且不算登录失效、不算 self-serviceable，401 回答落 AUTH，全程走 `classify_agent_error` + `record_failure`（修复前 50443 端口
  曾让 BUSINESS 行变成 TRANSIENT）。
- 流中途断开被重试（脚本化 model 抛真 `MidStreamFallbackError`）：断言消费方的 delta 序列没有重复（`Hello `、`world`）、第二个请求以
  片段 + 续写 user 轮结尾、ledger 一条消息。
- 断流续写（resume 模式，两条路由）：第一个请求流出 `Hello `、`wor` 后 RST（`resume-reset`）或静默超过 1s 客户端超时
  （`resume-stall`，夹具自检钉住它确实是包着 `ReadTimeout` 的 `MidStreamFallbackError`）；带 `CONTINUE_PREFILL` 的续写请求流出剩下的
  `ld.` 并正常结束。断言：两次请求、delta 每个字一次、存一条 `Hello world.`、续写请求的线上形状（片段是 assistant 文本、后面是续写
  user 轮、每步尾巴仍在最后；Anthropic 路由上片段带缓存断点，续写轮与带标签的尾巴被 litellm 合成一条 user 消息）。
  每个 resume 模式超过 4 个请求就回一个点名的 500，回归时快速失败而不是一直重发；计数在每次驱动前清零（`_resume_turn` 与
  `_provider_error` 都在发请求之前清），所以与测试顺序无关。
  `resume-restart`：续写请求从头再写全文——消费方收到的与原来的重放相同，存下的消息里也有这段重复。最后把一轮续写的事件经
  `LegacyEventAdapter` 喂给平台的 `ResponseProcessor` / `ExecutionState`：`final_output`（巡检帖与 `<my_reasoning>` 的来源）
  只有一份 `Hello world.`。
- 假 provider 线程内任何异常都回一个点名原因的 500，未知 mode 立刻、可读地失败（有测试）。
- 5xx 带 `retry-after: 120`（超上限）→ 忽略提示、按退避重试；5xx 带 `retry-after: 5` → 等 5s。
- 夹具自检：断流那行确实是 `MidStreamFallbackError`、Anthropic 403 确实是 `APIConnectionError`——litellm 升级改了映射时先红在这里，
  而不是让表里的行悄悄不再证明它声称的东西。
- 真 429 的 `Retry-After: 7` 决定等待时长。
- 生产装配：`LoopAssembly` 默认的 `StepRetry` 接的是本 turn 的 cancel——已按 Stop 时 30s 的 Retry-After 立刻返回。
- loop 级：脚本化 model 依次抛出这些真异常，生产 `StepRetry`（`rng` 置 0、`sleep` 虚拟化）——流中途断开被重试后正常收工；余额耗尽的
  429 只请求一次、落成 billing_error；30s 等待中途取消 → 只发过一个请求、虚拟只睡 0.2s、INTERRUPTED 收工、无错误事件；
  Retry-After 120（超上限）→ 不重试、不睡、落成 rate_limit；Retry-After 30 → 睡满 30 后重试成功。
