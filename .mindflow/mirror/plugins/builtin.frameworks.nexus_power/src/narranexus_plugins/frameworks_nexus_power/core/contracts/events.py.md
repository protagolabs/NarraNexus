---
code_file: plugins/builtin.frameworks.nexus_power/src/narranexus_plugins/frameworks_nexus_power/core/contracts/events.py
last_verified: 2026-12-02
stub: false
---

## 2026-12-02 — `TurnDonePayload` 去掉 `cost_usd`

turn 的钱由平台按 usage 算（[[loop]] 同日条目），turn_done（以及每回合 NDJSON 日志里的那一行）不再带 runner 侧的价格。

## 2026-12-02 — `continuations` 也计断流续写；新增 `empty_continuations`

`turn_done.continuations` 现在是本 turn loop 决定续写的次数：输出上限切断的续写，加上流吐过文本后断掉、重试时的续写（[[loop]]）。
新增必填的 `empty_continuations`：请求在要「剩下的部分」、而这一步什么都没写也没调用、且不是被输出上限截停的次数（被截停的空 step
照旧翻倍重放、报 OUTPUT_TRUNCATED，不计）。两者都是纯诊断，永不作上限、也不是
失败条件；`close_turn` 是唯一写入点（loop 的 `_close` 与 `finally` 兜底都传）。legacy 适配器的 `response.done` 不带这两个字段。

## 2026-12-02 — payload 声明补齐：`continuations`、`images`、`fatal`、`tool_use_start`、`steer_consumed`

- `turn_done` 多一个必填的 `continuations`：本 turn loop 要求模型续写被切文本的次数，纯诊断，永不作上限（铁律 #14，见 [[loop]] /
  [[output_cut]]）。`close_turn` 是 `turn_done` 唯一的写入点，每次都写它（默认 0），所以是必填。
- `tool_result` 的 `images`（每张图一条 `ToolImage.describe()` 描述，只在结果带图时出现）声明为可选键，用 `total=False` 基类——
  不用 `NotRequired`，因为本文件开着 `from __future__ import annotations`，运行时的 `__optional_keys__` 看不到它。
- `error` 的 `fatal`：`error` 唯一的发出点是 loop 的 `_fail`，每次都写，所以是必填。
- 新增 `ToolUseStartPayload`（`call_id` / `tool_name`）与 `SteerConsumedPayload`（`ids`），原来这两种事件没有声明。
  `steer_consumed` 仍不进 `VALID_EVENT_TYPES`（理由见下方 2026-08-24 条目）。

现在 loop 与账本发出的每一种事件（`VALID_EVENT_TYPES` 加 `steer_consumed`）都有一个 TypedDict；`test_loop_e2e` 的形状扫描
用真实发出的事件逐类型核对必填/可选键。

## 2026-12-02 — `Usage.context_tokens`

四个桶互斥：`input_tokens` 只是未命中缓存的那部分。占了多少上下文窗口要看整段 prompt =
input + cache_read + cache_creation，即 `context_tokens`。压缩触发、输出钳制、缓存命中率分母都读它；
拿 `input_tokens` 比窗口，缓存命中率越高压缩越晚（OpenAI 路由实测复现）。

## 2026-09-03（插件平台批 1）— 事件常量改从 `narranexus.contracts.agent_events` import

`agent_framework/loop/events.py` 已删除（无兼容垫片，铁律 #2），本文件对事件字典常量/构造器的
引用全部指向契约包；语义与线上值不变（`tests/snapshots/golden/agent_events.json` 钉住）。

## 2026-07-30 — TYPE_TOOL_USE_START（ui 轨）

工具名已到、参数仍在流式生成。UI 用它立刻显示「正在用 X」；参数齐后
TYPE_TOOL_USE 携带完整参数按同 call_id 覆盖。仅 ui 轨，不参与上下文重建。

# contracts/events — 两轨事件与账本条目类型

track=model(重建上下文)/ui(仅前端重放)是恢复/回放/压缩一切能力的前提(C1)。entry 即 schema:LedgerEntry 与未来 nexus_events 行同形,落库换 writer 不改类。压缩是追加 TYPE_COMPACTION replacement 条目,不是删除。payload 形状用 TypedDict 声明(R2),金样测试锁定。Usage.as_legacy_dict 同时给出双词汇 cache 键(遗留消费两种拼法都探)。Phase 固定枚举是正式决策(R4),伪相位走 hook。

## 2026-08-23(补)— TYPE_STEER_CONSUMED

新增 `TYPE_STEER_CONSUMED="steer_consumed"`(进 `VALID_EVENT_TYPES`):loop drain 后报「消费了哪些 steer_inbox 行」的
瞬态控制信号(非 ledger 行)。走独立 transport 行、被 driver 拦截,不需要 legacy adapter 翻译(见 [[runner.py]]/[[nexus_agent.py]])。

## 2026-08-24(补2)— TYPE_STEER_CONSUMED 不进 VALID_EVENT_TYPES

`TYPE_STEER_CONSUMED` 刻意**不**登记进 `VALID_EVENT_TYPES`:它走独立 transport 行、被 driver 拦截,从不作为普通事件
被校验或翻译;登记进「合法事件类型」会与它的 own-line/intercept 设计自相矛盾。
