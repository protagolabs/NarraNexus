---
code_file: tests/nexus_power/test_event_adapter.py
last_verified: 2026-12-02
stub: false
---

## 2026-12-02 — usage 穿过云端两跳进平台状态

`test_turn_usage_survives_the_runner_and_executor_hops_into_platform_state`：turn_done 经 LegacyEventAdapter →
runner 的 `ndjson_line` → `NexusAgent._line_to_event` → executor 的 `json.dumps({"event": …})` →
`RemoteAgentLoopDriver._handle_frame` → `ResponseProcessor` → `ExecutionState`（cost_records 的来源），断言四个
互斥桶原样到达、`total_cost_usd` 为 0（2026-12-02 起 loop 不报价，平台按 usage 定价）。只省掉了 socket；是云端拓扑的边界回归护栏，不是某个修复的红绿测试。

## 2026-09-10（B-05/#127）— TYPE_ERROR 的 `fatal` 透传

`fatal` 是框架自报的（终局 **且** 本 turn 未交付任何输出）：payload 带 `fatal: False` 时翻译结果
必须仍是 `False`（不被改回 `True`）；payload 不带这个键时取保守默认 `True`。

# tests/event_adapter — monologue 标志映射

text_delta→thinking_item 必须带 monologue:true(平台 reasoning 链靠它接通);
thinking_delta(CoT)必须不带。防止两者混淆导致 CoT 进 final_output 或独白丢失。
