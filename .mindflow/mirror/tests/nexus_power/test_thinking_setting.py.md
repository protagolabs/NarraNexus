---
code_file: tests/nexus_power/test_thinking_setting.py
last_verified: 2026-12-03
stub: false
---

# tests/thinking_setting — 槽位 thinking 开关落到线上字节

为什么断言字节：缺陷的一半是 litellm（`drop_params`）对目录外 model id 静默删掉 `thinking` / `reasoning_effort`，对自家
请求 dict 的单测会绿着而 provider 什么都没收到。所以一律用原始 socket 假 provider（复用 [[test_provider_error_retry]] 的
中性端口绑定、请求读取和 SSE 帧——随机端口含 401/429/502 等数字会让熔断判定翻转），让生产的 `LiteLLMModelClient` +
`LitellmClient` 打过去，断言收到的请求体。

- off：两条路由各自的关闭参数（anthropic `thinking.type=disabled`，openai `reasoning_effort=none`），含 `deepseek-ai/DeepSeek-V4-Pro`
  这个静默丢弃的案例；另一条路由的词汇不出现。on / 未设：两个键都不出现（行为不变）。
- 快速模式：off 压过 extras 里的 `reasoning_effort=low`；槽位未设时快速模式原样（对照）。
- 兜底：provider 拒绝关闭参数 → 同一步不带参数重发、本 turn 后续步不再带；与参数无关的 400 → 抛出、下一步仍带 off；
  重发撞 403 → loop 看到的是凭据失败而不是被挂在链上的拒绝（anthropic 路由的 403 只剩链上最内层状态码）；overflow / prefill / image
  都不重发；on 从不重发；已流出 delta 后的错误不重发；litellm 在本地拒绝关键字（anthropic 卡上的 `gpt-5.1`）→ 照常跑完，并断言兜底
  的 warning 确实打出（litellm 哪天改成静默丢弃，这条会红）。
- 实测必拒的模型（grok-4.5 / grok-4.7 两条路由、opus-5-5 的 openai 路由）只发一次且不带参数；同家族实测接受的照发。
  off 时每 turn 只打一条 info（model + route），on 时不打。
- transport 替身（真 litellm 异常类）：输出后的 INVALID_REQUEST、限流 / overflow 下挂 TypeError、非关键字 TypeError 都不重发；
  关键字 TypeError 重发（对照）、点名别的关键字的 TypeError 不重发；拒绝按注入的分类器判；assembly 只建一个分类器并交给 model client（与 loop 共用）。
- 重发 vs 锁定：不点名参数的 400（`flaky`）重发成功后不锁、无 refusal warning、下一步仍带 off；实测的两种拒绝措辞
  （「Reasoning is mandatory …」「does not support reasoning effort "none"」）各锁定一次、warning 恰一条。点名参数但不带参数重发也同样失败（`worded-reject`）→ 不锁，下一步仍带 off。错误只回显 model id（`x-ai/grok-4.20-0309-reasoning`、`…-Thinking`，「Received Model Group=<id>」，整串或去掉厂商段）→ 不锁；同样回显 id 但正文是真拒绝 → 锁定。
- `_THINKING_OFF_REFUSED` 结构检查（全小写、route 合法、`resolve_profile` 命中与不命中）。
- 云端链路：`build_agent_loop_request` 序列化 → 新 context 里 `apply_provider_configs` → `NexusAgent.agent_loop` 走真 runner
  子进程（关掉暖池，不留后台进程），两条路由 × off/未设。
- 未知槽位值按 auto，payload 能过 `TurnOptions` 校验。
