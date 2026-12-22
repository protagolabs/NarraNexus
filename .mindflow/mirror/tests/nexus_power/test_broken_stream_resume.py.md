---
code_file: tests/nexus_power/test_broken_stream_resume.py
last_verified: 2026-12-02
stub: false
---
# tests/broken_stream_resume — 吐过文本后断掉的流：续写，不重放

锁住 [[loop]] 断流续写一节的状态表。脚本化 model 抛一个按类名分类为 SERVER_ERROR 的异常（与 litellm 的
`MidStreamFallbackError` 同一行），生产 `StepRetry`（抖动 0、虚拟 sleep），生产形状的每步尾巴。真 litellm、真 socket 的两条路由
版本在 test_provider_error_retry。

- 续写：delta 不重复、续写请求末尾是片段 / `CONTINUE_PREFILL` / 尾巴、`continued` 指向片段、存一条消息、`continuations == 1`。
- 对照（基线上也是绿的）：只有 CoT、只有空白、只有半截调用 → 原请求重放；有表达工具时续写的片段是独白，不算交付（`fatal` True）；
  没有文本的 CoT 随重放丢弃（keep / strip 两种 profile）；半截回复工具参数仍按每次尝试各发一遍（钉住，作废信号不在本范围）。
- 半截调用前有文本：文本保留、半截调用丢弃，续写那一步的调用只执行一次并折进同一条消息。
- 最坏情况：模型从头重写 → 消费方收到的与原来的重放相同，账本里也有这段重复。
- 预算：每次只多写一个 token 就断 → 恰好 3 个请求（本 step 的尝试次数），等待递增（0.5s、1s），然后以本 step 的类别（server_error）
  失败；delta 不重复；被重试过的片段已提交（纯文本 turn 上 `fatal` 为 False），最后一次没被重试，它的文本像任何失败的 step 一样丢弃。
  断两次后成功 → 3 个请求、一条干净的回复。
- 续写那一步什么都没写就正常结束 → 干净收工，片段就是回复，不报错（钉住，见 [[loop]] 状态表）；`empty_continuations` 计 1 并打
  warning（断流续写与上限续写各一例）。普通空 step、以及上限切断后被 steering 截走的空 step（`_continuing` 仍为 True 但请求没在要
  续写）都不计；思考吃光预算、被上限截停的续写 step（翻倍重放后报 `output_truncated`）也不计。消费方提前停止、由 `run_turn` 的 `finally` 兜底收工时，那条 `turn_done` 同样带着这个计数。
- 续写请求被 prefill 拒绝 / 上下文溢出（压缩后重发）→ 重建的仍是续写请求，`CONTINUE_PREFILL` 只有一份。
- 等待中按 Stop：只发过一个请求、INTERRUPTED、无错误事件、片段已提交。
- 续写后又断一次 → 折进同一条；续写后被输出上限切 → 照常再续；`continuations` 两种都计。
- 部分 CoT：随片段保留（账本里与续写那一步的 CoT 以空行相接）；续写请求里发不发由 `thinking_replay` 决定（keep 发、strip 不发）。
