---
code_file: plugins/builtin.frameworks.nexus_power/src/narranexus_plugins/frameworks_nexus_power/core/_nexus_power_impl/modeling/output_cut.py
last_verified: 2026-12-02
stub: false
---

# modeling/output_cut — 输出上限切断的唯一判定

[[loop]] 每个 step 收流后调 `judge_output_cut` 一次，按返回值改自身状态；判定规则全在这里，loop 不再各写一份。

- 有工具调用或 stop_reason 不在 `TRUNCATING_STOP_REASONS` → None（常态）。
- 零文本零调用：模型把预算全花在隐藏思考上。能加大请求且本 turn 未重放过 → replay（地板乘数翻倍）；否则 exhausted。
  空 step 不需要 usage 佐证：没有别的解释。
- 有文本无调用：stop_reason 不单独可信（网关谎报过），要 `output_tokens >= 本步实际发送的 requested_max_tokens`；
  usage 为 0（provider 不报）才退回只看 stop_reason。确认被切 → continue；若本步已是续写 → exhausted。
- 「实际发送的预算」与 model client 用同一个 `requested_max_tokens`，钉住的 `max_tokens` 原样胜出。
- usage 佐证只会**漏判**、不会误判：网关悄悄把上限压到比我们请求的还低，或 usage 不含推理 token 而上限含，都会读成
  「没被切」，退回修复前的正常收工；不会把没被切的回复当成被切。

exhausted 的上报时机由 loop 决定（只在 turn 本要以 NO_MORE_ACTIONS 收工时），这里只给出错误文案。
