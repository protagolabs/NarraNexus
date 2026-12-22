---
code_file: tests/nexus_power/test_turn_cost_single_price_source.py
last_verified: 2026-12-03
stub: false
---

# tests/test_turn_cost_single_price_source — NexusPower 的 turn 按平台价目表记账

## 2026-12-02 — 一个价格来源

真 loop → LegacyEventAdapter → ResponseProcessor → ExecutionState → `record_cost`（真 SQLite schema）。两张价目表是替身：
平台表（[[model_pricing]] 的 `_load_litellm_table` 被换成假表）和「runner 表」（假模型的 `estimate_cost_usd`，代表 runner
按 litellm 内置表算出的数）。`_record` 照抄 step 4 的 `record_cost` 调用，不是调用 step 4 本身。

- `[cloud]` 变体多走 runner 的 `ndjson_line` → `NexusAgent._line_to_event` → executor 帧 → `RemoteAgentLoopDriver._handle_frame`；
  `[in_process]` 变体把 legacy 事件直接交给 ResponseProcessor。
- 两表不一致 / 只有平台表认识 / 只有 runner 表认识（记 $0）/ 都不认识（记 $0、token 照记）各一条；Claude Code SDK 报价优先、
  不报价框架按表定价各一条对照。

## 2026-12-03 — 平台侧的补缺层

`platform_tables` 在平台表之外再把 [[model_pricing]] 的 `_load_bundled_table` 换成假 bundled 表（含 `claude-retired-model`）。
新增两条（各跑两种拓扑）：只有 bundled 表认识的退役模型按**平台的** bundled 价记账（含 cache read，非 0，且不等于 runner 的数）；
`deepseek-ai/DeepSeek-V4.1-Flash` 按真实网关快照记账。上面「只有 runner 表认识（记 $0）」那条不换 bundled 表，仍然成立。
