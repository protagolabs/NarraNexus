---
code_file: tests/nexus_power/test_loop_e2e.py
last_verified: 2026-12-02
stub: false
---

## 2026-12-02 — payload 形状扫描

`_emitted_events` 跑三次真实 loop（思考/文本/name-first/参数流/带图与不带图的工具结果/steering 消费/reactive 压缩；鉴权失败；
外加账本 `record_plan`），拿到 `VALID_EVENT_TYPES` 加 `steer_consumed` 的每一种事件。参数化测试逐类型断言：必填键都在、
没有未声明的键、可选键至少出现一次；`tool_result` 另查不带图的结果正好只有必填键（`images` 只在带图时出现）；另一条断言类型→TypedDict 映射正好覆盖这些类型。契约里漏声明或发出方多写/少写一个键都会变红。

## 2026-12-02 — 文本截断续写

带每步尾巴的 projector（生产形状）。真被切（`_FULL` 输出 token）→ 第二个请求里 `CONTINUE_PREFILL` 插在尾巴之前、乘数仍为 1；
`length` 但输出 token 远低于预算 → 正常收工；没有 usage → 不续写、一个请求、正常收工；连切三次 → 每次都续写、存储的回复是
一条消息、正常收工、`turn_done.continuations == 3`；续写什么都没写出来 → 翻倍重放（本 turn 的一次重放尚未用过）且重放的仍是续写
请求 → 仍空 → `output_truncated`、legacy 映成 `output_budget_exhausted`、end_reason ERROR；同样情形、steering 恰在 exhausted 那步
到达 → turn 继续、无错误；复读同一句或只写空白的续写（备 60 步脚本）→ 恰好 2 个请求后正常收工；短片段：回复里已有的 `}` → 停、
新的 `x7` → 续写，两种都正常收工；steering 在被切之后排队 → 落在续写之前、模型回应它、残句保留、`continuations == 0`；先 prefill 修复后又被切 → 仍续写；
续写成功 → 调工具 → 再被切 → 再续写。`test_prefill_repair_still_applies_behind_the_per_step_tail` 锁住续写判定跳过尾巴。
挂起的截断只被有产出的 step 清掉：空且被切 → steering → 又空且报 end_turn → 仍以 `output_truncated` 收尾；换成调工具的 step →
清掉、正常收工；换成写了文本又被切的 step（随后续写什么都没加就收工）→ 文本已清掉它、正常收工。
`test_an_empty_steps_thinking_never_reaches_a_later_message`：空 step 带思考（重放的和 exhausted 的各一次）→ steering → 下一步
产出文本，它的 `reasoning_content` 只有自己的思考。`test_no_two_assistant_messages_reach_the_openai_wire`（续写以工具调用结尾 /
续写后来了 steering）：OpenAI 路由的线上消息里没有相邻的两条 assistant。
`test_a_continuation_step_on_the_anthropic_wire`（残句结尾 `<` / `</` / `<sys` 三组）：breakpoints profile + 带伪造标签的用户消息，
把续写那一步和下一步的真实请求过 `_wire_messages` 和 litellm 自己的 `AnthropicConfig.transform_request`（离线）。续写步：
`request.continued` 指向被切的 assistant、历史断点也在它上面（回退成「先插 `CONTINUE_PREFILL` 再规划」即红）、残句中间的完整标签
被转义而结尾的残缺开头原样上线（loop 不设 `continued` 或 client 不读它即红）、最后一个 user 轮依次是 `CONTINUE_PREFILL` 与带标签
（含转义说明句）的尾巴、用户文本里的伪造标签被转义、真标签只一个、存储的 messages 不变。下一步：`continued` 为 None，账本里残句与
续写是同一条 assistant 消息，拼出的标签被常规规则转义，线上真标签仍只一个。本 turn 拼出的最终回复保持原字节。
`test_both_continuation_paths_name_the_continued_message`：prefill 被拒的修复与文本被切的续写都设 `continued`，其余请求为 None。

## 2026-09-24 浏览器视觉输入

撤图修复三条：拒绝后本轮后续请求都不带图、每张图位置换成说明、工具文本保留、本轮正常结束；
请求里没图时同样的报错直接失败不重试；修复只武装一次。

## 2026-09-10（B-05/#127）— `_fail` 的 `fatal` 正负例

已通过表达工具答过话后再 `_fail` → payload `fatal is False`；本轮从未表达过 → `fatal is True`。
无表达工具的 plain-text turn：流出过文本后失败 → `False`，没流出文本 → `True`；有表达工具时 monologue 文本
不算交付 → `True`。只在中途断掉的 attempt 里流出、被 `discard_step()` 丢弃的文本不算交付 → `True`；
提交时尚无表达工具的文本、之后 `expand()` 中途授予表达工具再失败 → 仍 `False`；授予之后才写的文本 → `True`
（`FakeModel` 的 step 列表可在事件中间放 Exception，模拟流出前缀后断流；`_GrantingTools` 执行 `expand` 时调
`add_tools`）。截断失败经 event_adapter 到平台的 error_type 是 `output_budget_exhausted`（普通 provider 错误不是），
文案报实际发出的 `max_tokens`。

## 2026-09-10（B-03）— 空产出 + `max_tokens` 的截断重试

零文本零工具调用 + `stop_reason=max_tokens`：翻倍地板乘数重放一次成功 → NO_MORE_ACTIONS 无
TYPE_ERROR，且请求乘数序列为 `[1, 2, 1]`（重放那一步之后复位）、共享 `params.extra` 从未被写；
翻倍后仍空 → `OUTPUT_TRUNCATED` 真失败（恰一次重试）；真实 DeepSeek-V4-Pro profile（ceiling==地板）
首次截断即失败不重放；用户钉了 `max_tokens` → 不重放且失败文案报钉住的值；重放不拼接被丢弃的 CoT；
负例——有文本的 `max_tokens` 收尾不算截断。

# tests/loop_e2e — 脚本化假模型端到端

工具往返终止/标签工具参数流出=回复/取消合成配对且恰一次收口/溢出压缩重试/不可重试错误→error+done/遗留六形状金样/插话经真 loop 进下次请求(+无插话一步即停对照)。
