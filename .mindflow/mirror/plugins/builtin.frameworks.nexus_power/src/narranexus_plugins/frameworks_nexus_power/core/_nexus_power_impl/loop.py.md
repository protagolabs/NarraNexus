---
code_file: plugins/builtin.frameworks.nexus_power/src/narranexus_plugins/frameworks_nexus_power/core/_nexus_power_impl/loop.py
last_verified: 2026-12-06
stub: false
---

## 2026-12-06 — 删除 `_stream_step` 里「call_id 此时才知道」的补丁

原来在 `tool_use` 到达时若 `tool_use_start` 的 call_id 为空，就把后来的 id 补进 stream_meta——只影响 finalize 补发的
那一小段增量，此前流出的回复增量仍是空 id，修不了「流式气泡和完成调用对不上 → 同一回复两遍」。现在 call_id 在
`tool_use_start` 时定死是 [[model]] 的契约，由 [[model_client]] 保证（唯一生产者；`AnthropicDirectClient` 直接抛
NotImplementedError、从不装配），补丁成为死分支，按铁律 #2 删除。

## 2026-12-02 — `_close` 不再给 turn 定价

`turn_done` 只带 usage 和 model，平台用自己的价目表算钱（与 codex 等不报价的框架同一条路）。原来这里按 runner 进程里的
litellm 价目表算 `cost_usd`，平台又优先采用它；而 runner 钉的是 litellm 内置的价目表（executor 不联网拉表，见 [[runner]]），
平台进程默认用联网拉到的那份（拉不到才回落内置表），于是 NexusPower 的账按另一张、更旧的表记（DeepSeek-V4-Pro $0.435/$0.87 对 $1.32/$3.96 每百万 token）。

## 2026-12-02 — 吐过文本后断掉的流：续写，不重放

流已经吐出文本、随后中途断开（litellm `MidStreamFallbackError`）或卡住读超时，被 `StepRetry` 重试时，原来是丢掉这次尝试、从头
重放。已经发出的 delta 收不回来，消费方于是先收到断掉那次的半句、再收到重放的全文；NexusPower 的文本是独白，重复会随
`record_thinking` 进入 `final_output`、event_log、下一轮历史和巡检帖。现在通用重试分支在 `should_retry` 批准之后，若断掉那次
有非空白文本，就把它（连同产生它的那段 CoT）作为片段提交（`ledger.keep_fragment`），置 `_continuing`，用 `_build_request` 发
续写请求——与输出上限续写同一条路：同一个 `CONTINUE_PREFILL` 插入、同一个 `ModelRequest.continued`、同一个账本折叠，没有第二份
续写逻辑。只有这一个判定点；压缩、prefill 修复、撤图三条修复分支照旧丢弃后重放（它们是请求被拒，实际不会在流出内容之后发生）。

状态表（step 结果 × 错误是否可重试 × 已发出什么 → 动作）：

| 结果 | 可重试且 `should_retry` 批准 | 已发出 | 动作 |
|---|---|---|---|
| 中途失败 | 是 | 非空白文本（后面有没有半截调用都一样） | 提交片段（文本 + CoT，丢掉半截调用），续写请求（照常消耗本 step 的重试次数） |
| 中途失败 | 是 | 什么都没有 / 只有 CoT / 只有空白 / 只有半截调用 | 丢弃，原请求重放（不变） |
| 中途失败 | 否（不可重试、次数用完、限流 Retry-After 超上限） | 任意 | 丢弃本次尝试，`_fail`（不变；之前续写时提交的片段留着） |
| 请求被拒：溢出 / prefill / 图片 | — | 实际为空 | 丢弃，各自修复后重放（不变）；若发生在续写请求上，`_continuing` 仍在，重建的仍是续写请求 |
| 成功 | — | — | OUTPUT CUT 判定（不变）；续写那一步又被上限切了，照常再续 |
| 续写那一步成功，什么都没写、也没调用，且不是被上限截停 | — | — | 正常收工，片段就是回复，不报错；计入 `empty_continuations` 并打一条带 thread / model 的 warning（被上限截停的空 step 照旧翻倍重放 / OUTPUT_TRUNCATED，不计） |

- **续写就是一次重试**：和重放一样消耗本 step 已有的尝试次数（`StepRetry` 的 `max_attempts_per_step`，默认 3，#459 起；次数本身
  待 Owner 定），退避照常递增，次数用完就像以前一样失败。所以一条回复在一个模型 step 内最多扛得住（次数 − 1）次断流；每个成功结束的
  step 重新拿到一份。
  这是既有的每 step 重试预算，不是新加的上限。
- **steering 推迟一次调用**：续写在重试循环里直接 `continue`，不经过 DRAIN_STEERING——排队的 steering 和重放时一样要等一个模型调用；
  上限切断的续写才和普通 step 一样经过 DRAIN。
- **续写什么都没写就收工**：模型被要求接着写、却什么都没加并正常结束，turn 干净收工，片段就是回复，不报错。这是模型自己的判断：流可能
  在最后一段文本之后、结束帧之前才断，此时片段本就完整；我们分不出「完整」和「放弃」，报 OUTPUT_TRUNCATED 会把这类完整回复误报成截断。
  上限续写以非截断 stop 空着收尾时也是同样处理。用户看到的行为不变，但这一步留下诊断：`turn_done.empty_continuations` 加一，
  并打一条带 thread / model 的 warning。判据三条同时成立：这一步什么都没产出；截断判定没有结论（`cut is None`——被上限截停、思考吃光
  预算的空 step 照旧走翻倍重放 / OUTPUT_TRUNCATED，不计）；这一步的请求确实在要「剩下的部分」（`request.continued` 不为 None，两种
  续写都算，prefill 修复的续写也算）。不看 `_continuing`：steering 截走续写那一步时 `_continuing` 仍为 True，但那个请求并没有要续写。
  只是诊断，从不作为失败条件。
- **等待、Retry-After、Stop 不变**：保留发生在 `should_retry` 返回 True 之后，所以等待与取消轮询照旧。等待中按了 Stop，
  `should_retry` 提前返回 True，片段照样提交（与任何取消时已流出的 delta 留在账本上一致），循环顶部的取消检查以 INTERRUPTED 收工，
  不再发请求、无错误事件。
- **交付判定不另设特例**：片段提交就是一次文本提交，`_turn_text_streamed` 按原规则（提交时没有表达工具）置位。于是纯文本 turn 上，
  续写之后若终局失败，`fatal` 为 False（平台记 `recovered_after_reply`）；有表达工具的 turn 上片段是独白，不算交付，`fatal` 只看
  `_turn_expressed`。job 侧（#455）的判定不受影响：非致命错误只有在证明交付（回复工具调用 / 房间发帖）时才算成功，纯文本从不算。
  不重试的失败不提交片段，所以「断掉那次的文本不算交付」在那条路径上照旧（`test_plain_text_discarded_by_a_broken_attempt_is_not_delivery`）。
- `continuations` 计的是 loop 决定续写的次数（上限切断与断流续写都算；等待中被取消、没发出的那次也算，与上限续写同一口径），仍不是上限。
- **最坏情况**：模型无视续写指令、从头再写，消费方收到的与原来的重放相同，另外本 turn 账本里也多了这段重复。
- **仍会重复的（不在本次范围）**：只有 CoT 就断、以及输出预算 REPLAY，CoT 会再显示一遍（不进 `final_output` / 历史）；半截工具调用
  没有作废信号——前端留着那次的 pending 行（非回复工具）或半截的流式回复气泡（回复工具），刷新后消失（两者都不持久化）；NarraMessenger 语音轮的
  `VoiceDeliveryBridge` 会把半截 speak 文本连同重发的全文一起放进投递的消息；`.nexus_power/*.ndjson` 里留着断掉那次的 delta 行。

## 2026-12-02 — 重试循环顶部查取消

MODEL_STREAM 的内层重试循环原来没有取消边界：重试等待（`StepRetry`，最长可到 provider 的 Retry-After 上限）里按了 Stop，
等完还会再发一个付费请求，`_stream_step` 收到第一块才发现取消。现在每次进入（含所有重放：重试、压缩后重发、prefill 修复、
撤图重放）先查 `a.cancel.requested()`，已取消就以 INTERRUPTED 收工。为什么必须在 loop：只有 loop 能结束 turn；`StepRetry`
只能把等待提前结束，它若返回 False，loop 会把一次用户取消报成 `_fail`（错误事件）。

## 2026-12-02 — 截断判定搬出 loop；有文本被切且在推进→续写，报错推迟到收尾点

两种「输出上限切断」形状的判定合并进 [[output_cut]] 的 `judge_output_cut`（返回 replay / continue / exhausted / None），
loop 只按结果改状态，体积从 799 行降到 782 行。

- **空 step 的思考一律丢弃**：零文本零调用的 step 不折成任何消息，但它的 thinking 还在缓冲里。判定之前先 `discard_step()`
  （不论随后是 replay、exhausted 还是 steering/提醒带来的下一步），否则下一个折叠的 step 会把这段被放弃的 CoT 拼进自己的
  `reasoning_content`。有文本的 step 绝不丢。
- **零产出**（B-03）：判定不变——本 turn 那一次重放还没用过且翻倍能加大请求 → 翻倍地板重放（`_truncation_retried`，每 turn 一次）；
  否则（已重放过、加不大请求、或翻倍后仍空）→ exhausted；
  **变的是报错时机**：不再当场失败，推迟到 turn 本要收工的那一刻（见下）。
- **有文本、无调用**（新）：原来落进 STOP_CHECK 当 `NO_MORE_ACTIONS` 正常收工，不续写、平台也看不出被截断。现在 stop_reason
  必须被 usage 佐证（`output_tokens` 达到本步实际发送的 `requested_max_tokens`）——网关谎报 stop_reason 有前科；**没有 usage
  就不续写**（只会漏判、不会误判，见 [[output_cut]]，忽略时打一行 info 日志）。确认被切 → 置 `_continuing`，`_build_request`
  追加 `CONTINUE_PREFILL`。**只要在推进就续写**：推进按本步自己的文本判——全是空白、或在被续写的那段里**逐字**出现过（模型在
  原样复读），就不算推进，判定为 None、按正常 STOP_CHECK 收工；这一步的文本（复读的那段）也折进被续写的那条消息；纯文本就是回复时，用户会看到这段重复出现——它已经流式发给了 UI，留着才让存储的内容与 UI 显示的一致。近似复读（带计数器、大小写或空白变了）算新文本，
  会一直续写。推进不计次数（铁律 #14），本 turn 续写了几次作为诊断记在 `turn_done` 的 `continuations` 里。一个不停写新内容（含近似
  复读）的模型唯一的边界是上下文窗口：每次续写都把整段回复再发一遍，输入一路涨到 provider 报溢出；reactive 压缩用的默认压缩器只裁
  工具结果，纯文本续写链里没有（或裁完了）就无可压缩，`_fail` 以 CONTEXT_OVERFLOW 收尾——本 turn 已交付过（有表达工具调用，或没有
  表达工具时已提交过文本）则 `fatal` 为 False。续写那一步什么都没写出来，才落进上面的零产出分支。
  刻意的不对称：被切的一步若可见文本只是回复里已有的短片段，直接正常收工、不报错（与 dev 上首次碰到上限时的行为相同）；零产出则先
  重放、再报 OUTPUT_TRUNCATED——前者模型确实写过东西，后者什么都没有。
- **steering 照常在续写步之间落地**：续写和别的 step 一样经过 DRAIN_STEERING（在 WAIT / STOP_CHECK 之前才 `continue` 去续写）。
  排队的 steering 在被切那一步之后就进来，模型去回应它而不是被要求续写，残句原样留着——用户随时可以改道，和工具步之间一样；
  只有 replay 会把 steering 推迟一个模型调用。
- **exhausted 不立即失败**：记进 `_unreported_cut`，照常走 DISPATCH / DRAIN_STEERING / WAIT / STOP_CHECK；只在 turn 本来要以
  `NO_MORE_ACTIONS` 收工的那一刻（静默 turn 提醒也没触发时）才 `_fail(OUTPUT_TRUNCATED)`。之后任何**确实产出了东西**的 step
  （文本——哪怕又被切、随后续写——或工具调用）清空它——平台绝不当打断者；产出为空的 step（哪怕报 end_turn）不清，turn 照样以
  OUTPUT_TRUNCATED 收尾，否则又回到「静默空回复」。平台侧仍是既有的 `output_budget_exhausted`（熔断豁免、`fatal` 按是否已交付）。

状态表（step 结果 × 是否有挂起的截断）：

| 本步结果 | 判定 | 之后 | `_unreported_cut` |
|---|---|---|---|
| 有调用 | None | DISPATCH → 下一步 | 清空 |
| 有文本、未被切（或无 usage 佐证，或没有推进——没有推进时本步的复读文本也折进消息） | None | DRAIN / WAIT / STOP_CHECK | 清空 |
| 有文本、被切、佐证且在推进 | continue | DRAIN：有 steering → 回应它；没有 → 续写请求 | 清空 |
| 空、截断 stop、可翻倍且未重放过 | replay | 直接下一步：同一请求翻倍地板重发（本步是续写就仍是续写请求；steering 推迟一次调用） | 不变 |
| 空、截断 stop、不能再大 | exhausted | DRAIN / WAIT / STOP_CHECK | 置位 |
| 空、非截断 stop | None | DRAIN / WAIT / STOP_CHECK | 不变 |

STOP_CHECK 要收工时：先给静默 turn 提醒（一次）；否则有挂起截断 → `_fail(OUTPUT_TRUNCATED)`，没有 → `NO_MORE_ACTIONS`。
steering / wait 带来的输入总会得到它的那一步。由此：截断之后不会以「什么都没交付」干净收工（只有产出能清空）；平台不打断
（报错只在本要收工时，steering 在续写之间照常落地）；完整的回答不会被报成截断（文本分支从不 exhausted，佐证要求 usage）；
逐字复读或空白的续写会停（不算推进）；近似复读只受上下文窗口约束（见上）。

**续写判定跳过尾巴**：投影末尾常是每步尾巴（system 消息，计划/来源/回复工具全空的静默 turn 时尾巴为空、不出现），原来只看
`messages[-1]`，有尾巴时 prefill 续写修复从不生效。现在用 [[projector]] 的 `conversation_end` 找对话结尾，续写消息插在尾巴之前。

**续写步的历史断点留在账本消息上**：`plan_cache` 在插入 `CONTINUE_PREFILL` **之前**对投影本身规划。否则 `conversation_end`
会把这条临时修复消息算进历史，第二枚断点落在它上面——它不进账本、之后没有任何一步再发它，这一步的缓存写入无从复用。
插入点是 `end`，在所有已规划下标之后，下标不移位。Anthropic 线上该步的实际形状（被切的 assistant 文本带断点 → 同一个
user 轮里先 `CONTINUE_PREFILL` 后带标签的尾巴、用户文本与 assistant 残句里的伪造标签只在线上被转义、存储的 messages 与最终回复不变）由
`test_a_continuation_step_on_the_anthropic_wire` 经 litellm 自己的 `AnthropicConfig.transform_request` 锁定。

**被续写的消息由 loop 点名**：插入 `CONTINUE_PREFILL` 的那一处（prefill 被拒的修复和文本被切的续写共用）同时把被续写的
assistant 在投影里的下标放进 `ModelRequest.continued`；其余请求为 None。只有 loop 知道那条 user 消息是自己插的，
[[model_client]] 据此让残句结尾不被转义（模型从真实字节接着写）。

对 job：这里的 ERROR 收尾带 `fatal = 未交付`。job 触发器（#455，已在 dev）对非 fatal 的错误看是否已交付：已交付的记成功（房间来源的 job 只认本 turn 在来源房间的帖子，其余 job 认 job 来源回复工具的调用；纯输出文本不算交付），未交付的记失败。

**续写折进被续写的那条消息**：账本（[[turn_ledger]]）把紧跟在纯文本 assistant 后面的 step 折进那一条，本 turn 投影里回复是一条消息、
两条路由上角色都交替，下一步残句与续写就是同一段文本（跨 turn 的历史由 `history_projection` 从事件日志重建）。

测试：`test_text_cut_by_the_output_cap_gets_one_continuation`、`test_a_length_stop_the_usage_contradicts_is_a_normal_finish`、
`test_a_provider_without_usage_is_not_continued`、`test_a_reply_cut_three_times_is_continued_each_time`、
`test_a_continuation_that_writes_nothing_is_exhausted`、`test_an_empty_steps_thinking_never_reaches_a_later_message`、
`test_no_two_assistant_messages_reach_the_openai_wire`、`test_a_pending_cut_is_settled_by_text_that_is_then_continued`、
`test_a_continuation_without_progress_ends_the_turn_cleanly`、`test_a_short_continuation_is_judged_on_whether_it_is_new`、
`test_a_steer_lands_between_continuation_steps`、
`test_an_exhausted_continuation_still_lets_a_queued_steer_through`、`test_a_cut_after_a_prefill_repair_still_gets_its_continuation`、
`test_the_continuation_rearms_after_a_step_completes_normally`、`test_prefill_repair_still_applies_behind_the_per_step_tail`、
`test_a_pending_cut_survives_a_later_step_that_produces_nothing`、`test_a_pending_cut_is_settled_by_a_step_that_calls_a_tool`。
`test_a_brief_but_real_answer_is_not_treated_as_truncation` 保留（2 个输出 token，usage 与 stop_reason 矛盾）。

## 2026-09-24 浏览器视觉输入

新增第四种「先修请求再重放」：`IMAGE_INPUT_REJECTED`。用户选的纯文本模型（铁律 #15，平台不干预选型）
遇到截图会回确定性 400；若不处理，本轮之后每一步都会再撞，平台就成了打断源。修复条件三者同时成立：
分类为 IMAGE_INPUT_REJECTED、本轮尚未启用、**被拒请求里确实带了图片**。启用后 `_build_request` 对
本轮剩余所有请求把 image_url 部件换成 `IMAGE_WITHHELD_NOTE`（陈述事实：模型看不到这张图），只改请求、
不改 ledger。只武装一次；没带图却报这个错说明不是图片问题，直接诚实失败，不做字节相同的重试。
实测（2026-09-24）：NetMind 对 DeepSeek-V4-Pro 是静默吞图不报错，模型自述看不到；此修复针对会直接
400 的 provider（DeepSeek 官方、OpenAI 文本模型、vLLM 等）。

## 2026-09-10（B-05/#127）— `_fail` 自报 `fatal = not self._turn_delivered()`

`_fail()` 的 TYPE_ERROR payload 带 `"fatal"`，契约正文只在 [[response_processor]]（终局 **且** 未交付）。
本框架的判据 `_turn_delivered()` 两条腿：
- 本 turn 见过表达型调用（`_turn_expressed`，DISPATCH 维护）→ 已交付；
- 或本 turn 有**已提交**的 plain-text 回复（`_turn_text_streamed`）→ 已交付。它只在 run_turn 里某个 step
  **提交成功那一刻**（`if error is None:`，`step_meta` 每次 attempt 都 clear，所以必须就地读）置位，条件是
  该 step 有文本（`had_text`）**且此刻**没有任何表达工具（`expression.names()` 为空，team patrol 这类
  plain-text turn，平台直接投递正文，见 harness/expression.py 文件头）。
  - 不在 delta 到达时置位：中途断掉的 attempt 的文本只有在重试把它作为片段提交时才算提交（见上面断流续写一节）；不重试就被丢弃，不算交付。
  - `names()` 在提交时快照而不是在 `_fail` 时读：`expand()` 可在 turn 中途授予表达工具（DISPATCH 在提交
    之后），失败时刻再读会把之前已作为正文交付的文本事后判成 monologue。
有表达工具时文本是 monologue、不投递给任何人，**不**算交付。`_turn_delivered()` 只是两个布尔的或。

测试：`test_fail_after_an_already_expressed_reply_is_not_marked_fatal`、
`test_fail_with_no_prior_expression_is_marked_fatal`、
`test_plain_text_turn_that_already_spoke_is_not_marked_fatal`、
`test_plain_text_turn_that_never_spoke_is_still_fatal`、
`test_monologue_text_on_an_expressive_turn_does_not_count_as_delivery`、
`test_plain_text_discarded_by_a_broken_attempt_is_not_delivery`、
`test_plain_text_committed_before_a_mid_turn_grant_is_still_delivery`、
`test_plain_text_after_a_mid_turn_grant_is_monologue`。

## 2026-09-10（B-03）— 空产出 + `max_tokens` 不再被 STOP_CHECK 误判成 NO_MORE_ACTIONS

**问题形状**：MODEL_STREAM 成功返回，但这个 step 零文本、零工具调用，`stop_reason`
落在 `_TRUNCATING_STOP_REASONS`（`"length"`/`"max_tokens"`）——不是「模型无事可做」，
而是默认思考的模型把 CoT 全部吃进了 output budget，答案还没写出来预算已见底
（NetMind DeepSeek-V4-Pro 实测）。原来这个形状落进 STOP_CHECK，当作
`EndReason.NO_MORE_ACTIONS` 静默收工，final_output 与 error_message 双空
（2026-09-08 triage：25-45% 平台 job run 这样消失）。判「零文本」靠 `_stream_step`
新增的 `step_meta["had_text"]`（每个非空 `text_delta` 置位），不是只看 `step_calls`
——后者会漏掉「吐了字但没调工具」的真实产出。

**处理**：在 POST-STREAM 取消边界之后、DISPATCH 之前判这个形状。

- 真正修好事故的是 [[profiles]] 的思考地板（1_024 → 8_192）。本分支只是兜底重试。
- 重试 = 地板乘数翻倍后重放整个 step，仅一次（`_truncation_retried`，与
  `_continuation_turn`/`_expression_nudged` 同一「修复只武装一次」纪律）。乘数走
  `ModelRequest.floor_multiplier`（[[model]]），**不**写进整个 turn 共享的
  `a.params.extra`。
- **只有能真正加大请求才重放**：`current_budget` / `new_budget` 都由 [[profiles]] 的
  `requested_max_tokens`（client 实际发送值的唯一来源）按当前乘数 / 乘数 ×2 求出，
  `new_budget > current_budget` 才重放；否则直接
  `_fail(OUTPUT_TRUNCATED)`，不重放一个逐字节相同、注定又空的请求。两种「翻不动」：
  ceiling 已等于地板——catalog 里四个 `thinks_by_default=True` 的模型（V4-Pro/V4-Flash/
  o3/o4-mini）ceiling 全是方言默认 8_192，等于思考地板，所以**对这四个模型重试永远不触发**；
  或用户在 `params.extra` 钉了 `max_tokens`（`requested_max_tokens` 原样返回钉住值，两次求值
  相等）。后者今天无触发面（平台没有任何代码往 `llm_extra` 写 `max_tokens`）。失败文案报
  `current_budget`，即实际发出的值。
- 失败的 error_type 是 `OUTPUT_TRUNCATED`，[[event_adapter]] 把它映成平台的 `OUTPUT_BUDGET_EXHAUSTED_ERROR_TYPE`（[[runtime_message]]），熔断据此不记账；文案不再承担任何匹配职责
  （[[circuit_breaker]]）。重放是 `continue` 回外层循环，由外层重建 request，这里不重复构建。
- 重放前调 `ledger.discard_step()`：空 step 在 `_turn_messages` 里什么都没留下，但它的
  `_step_thinking` 没被 `_fold_step_message` 的 early return 清掉；不 discard 的话，
  重放那一步的 CoT 会拼到废弃 CoT 后面一起进 `reasoning_content`（deepseek 行
  `thinking_replay="keep"` 会原样回传，provider 要的是产生本次 tool call 的那段 CoT）。
- **乘数只服务被重放的那一步**：截断判定一过（该 step 有产出），乘数复位为 1。地板刻意
  压过 headroom（见 [[profiles]]），粘性乘数会让本 turn 后续每一步（input 只增不减）都
  带着放大后的地板越墙。`_truncation_retried` 不复位，所以同一 turn 再次截断直接失败，
  不会循环。
- 翻倍后仍空 → `_fail(OUTPUT_TRUNCATED)` 真失败，不无限重试（铁律「不设硬顶」指不因慢/久
  砍轮次，不是连续两次零进展也继续喂钱）。
- 取舍：这个判定在 DRAIN_STEERING 之前且重放直接 `continue` 回 PROJECT，被截断那一步期间
  到达的 live-steering 消息会晚一次 model call 才被 drain（不丢，只是延后；每 turn 至多一次）。

测试（`tests/nexus_power/test_loop_e2e.py`）：
`test_truncated_empty_step_retries_with_doubled_budget_then_succeeds`、
`test_floor_multiplier_resets_after_the_retried_step_succeeds`（乘数序列 `[1, 2, 1]`）、
`test_truncated_empty_step_fails_after_one_retry`、
`test_truncation_with_a_pinned_max_tokens_fails_without_replay_and_reports_it`、
`test_a_brief_but_real_answer_is_not_treated_as_truncation`（负例）、
`test_truncation_fails_immediately_when_the_real_ceiling_cant_grow`（真实 V4-Pro profile）、
`test_replayed_step_after_truncation_does_not_concatenate_reasoning`、
`test_truncation_failure_message_carries_the_breaker_exemption_marker`。

## 2026-09-03（批 2a.5）— 模型请求用 `model_tools()`

发给模型的 tools 数组改取 `a.tools.model_tools()`（deferred 不上榜）；其余路径仍看 `visible_tools()`。

## 2026-08-13（管线审后）— expressed 记账走契约裁决器、只数 parse-valid

置位从 DISPATCH 首行移除：截断参数的回复调用是「回答不执行」，零投递却标已表达，
nudge 在它最高概率的触发场景（长 speak 参数撞 output 上限）失效（管线审 I#1）。
现在 STOP_CHECK 前用 `expression.turn_had_expression([c for c in step_calls if
c.parse_error is None])` 一次性算——语义回归 ExpressionContract 唯一裁决器；
hook-denied 仍算已尝试（nudge 不该怂恿重试被禁工具）；记账在 steering drain 之前，
steering continue 不丢账。突变锁 test_expression_nudge_fires_when_the_only_reply_call_failed_to_parse。

## 2026-08-13 — mute-turn nudge（opt-in，语音轮）

STOP_CHECK 关轮前：若 `assembly.expression_nudge` 开且本轮零 expressive 调用而
表达面非空，注入一条 steering 提醒（prompts.expression_nudge，点名默认回复工具）
再给一步；至多一次（`_expression_nudged`），nudge 后仍沉默则正常收轮——只加步、
不锁死、不 force-stop（铁律 #14）。默认关：群聊/bus 的合法静默不受影响。动机：
8/13 对抗实测 1/22 语音轮对乱码 STT 输入闷声（'纳指鸡'），语音轮无回复=坏结局。
expressive 见闻在 DISPATCH 处累计（`_turn_expressed`）。

## 2026-07-31 — 截断措辞不再被 stop_reason 一票否决

unparsed_call_result 现在主要看 call.truncated(字节证据),stop_reason 降级为佐
证(_TRUNCATING_STOP_REASONS 增补 "max_tokens",Anthropic 原生词汇,原来只认
OpenAI 的 "length")。两条自救方向是相反的——「发小一点」vs「发对一点」——所以
点错比不说更糟:网关把被切断的调用报成 tool_use,模型据此判定是转义问题,原样重
发同一个 15KB 调用,连撞三轮直到 turn 结束(agent 初号机,dev 2026-07-30)。

## 2026-07-31 — prefill 被拒:补一轮续写 user 消息,只补一次

某些后端拒绝以 assistant 结尾的对话。真 Anthropic 接受,所以**原样发,撞了再
修**——网关那种无条件预防式改写会对本来能接受的后端也白付代价。
PREFILL_REJECTED 在 MODEL_STREAM 的错误分支里拦下(和 CONTEXT_OVERFLOW 同一位
置、同一形状:修请求→重放 step),置 _continuation_turn 后 _build_request 在投影
结果**后面**追加 CONTINUE_PREFILL 用户消息。

三条纪律:①只武装一次——反复追加就是自旋,而且每份都在叠加同一句指令。注意这是对
**修复**的约束,不是对错误的判决:这类 400 多数在说「哪个后端接的」而不是「我们发了
什么」(2026-07-31 实测:失败那轮的真实形状重放三次全 200),所以修复用完之后仍然交给
重试策略,不是当场判死;②追加的消息是
**传输层修复不是轮次历史**,不进账本、不带到下一轮;③**武装 ≠ 每次都贴**——追加
必须再判一次「投影确实以 assistant 结尾」。`_build_request` 一个 turn 内会被调用
多次(每 step 一次、压缩重试一次、prefill 修复一次),只看标志位会在修复成功之后
继续贴:那时投影结尾已是 tool result,这句「接着上次说、不要复述」是**假的**,还会
压掉工具返回后本该有的正常表述;Anthropic 方言下 tool_result 本身装在 user 消息里,
再贴一条就是连续两个 user,目前只靠 litellm 合并同角色消息才没炸。

## 2026-07-30 — 残缺参数的调用「被回答」而不是被执行

参数 JSON 没解析成功的 tool call(典型:输出 token 上限把 arguments 流切断,
finish_reason=length)在 DISPATCH 里短路:不过 hook、不进通道,直接合成错误
result 回给模型。措辞工具无关(铁律 #4)且明说自救路径——length 停机时点名
「输出上限 N 切断了参数,请分多次小调用/用编辑工具增量扩展」;业界实测弱模型
拿到裸 parse error 不会可靠自修复(codex#19765)。stop_reason 经 _stream_step
的 step_meta 出参带到 DISPATCH(tool_use 事件先于 done 到达,截断上下文只能
事后补)。旧行为=带着 {} 参数执行,write_file 落到 workspace 根报
「Is a directory」,把模型引向路径排查死胡同(2026-07-30 事故)。

## 2026-07-30 — tool_use_start 不再被 continue 吞掉

`_stream_step` 原来在 `include_arg_deltas` 分支里对 tool_use_start 做完
extractor 设置就 `continue`，事件到不了账本。现在设置完落到
`ledger.record_model_event`，由账本发「名字先行」ui 事件（TYPE_TOOL_USE_START）。

# loop — 相位推进器(≤500 行门禁)

## 2026-07-30 — 流内取消:显式 aclose + 后流边界

`_stream_step` 每个模型事件前查 cancel,命中即 `await stream.aclose()` 再 break——
裸 break 会把生成器(和它的 HTTP 流)留到 GC,继续为没人读的 token 付费。配套在
MODEL_STREAM 与 DISPATCH 之间加取消边界:没有它,被中途掐断的纯文本流会落进
STOP_CHECK 关成 NO_MORE_ACTIONS——用户打断被伪装成自然结束。已流出的 delta 留在
账本,close 时折叠进 assistant 消息(打断的工作是历史,不是垃圾)。

只决定「下一步做什么」:一切分叉是策略调用、一切能力是通道调用,扩展路线图零改本文件。硬保证:取消只落安全边界且绝不切开配对(合成收口);任何终止路径恰好一个 turn_done(计费链唯一源,finally 兜底);CONTEXT_OVERFLOW→压缩+重试(有进展才重试,防死循环);本文件永不出现轮次/时长上限(铁律 #14)。参数流式:tool_use_start 建 extractor、arg_delta 喂片、tool_use finalize 校齐(流出文本==最终值不变量)。

## 2026-08-23(补)— DRAIN_STEERING 后发 TYPE_STEER_CONSUMED

drain 出注入并 `record_steering` 后,读 `a.steering.take_consumed()`([[steering.py]]),非空则 `yield` 一个
`TYPE_STEER_CONSUMED`(transient ui-track、seq=-1、payload={"ids":[...]},见 [[events.py]])。这是「游标随真消费
前进」的信号源:transport 拦截它、告诉 producer 哪些 steer_inbox 行被真读到(见 [[message_bus_trigger.py]] 补5)。
无 id 时不发。

## 2026-08-23(补2)— 消费信号的 at-most-once 残留(架构标记)

「consumed」= drain 进本 turn 的 ledger、在模型真动它**之前**发信号。相对被关掉的 push-窗口的残留:子进程在这行 flush
后、模型动作前崩溃 → 游标推进却无输出(at-most-once);`record_steering` 抛异常 → id 滞留 inlet 未上报 → 之后重投(非丢失)。
两者都**严格窄于**每 turn 的 push-窗口。trigger 批仍 at-least-once,steer 崩溃时 at-most-once——一个后人该知道、但本 PR 不修的
不对称。loop.py:260 有对应注释。

## 2026-08-24(补3)— steer_consumed 直接 yield,不过 `_log`

`TYPE_STEER_CONSUMED` 现在**直接 yield**、不经 `_log`:它是瞬态控制信号、不是 ledger/NDJSON-truth 行。过 `_log` 会
每次 drain 写一条 seq=-1 进「未来 nexus_events 表镜像」文件,一 turn 几十条会在 `(thread_id,seq)` 键上互撞。直接
yield 让「不是 ledger row」这句话成真。serve_turn 仍能收到(yield 是流,`_log` 只是旁路 sink)。

## 2026-08-23 — WAIT_FOR_INPUT 边界(wait 工具)

DRAIN_STEERING 之后、STOP_CHECK 之前插 WAIT 边界:agent 调 `wait_for_input`(见 [[wait_channel.py]])→ `a.wait.pending`
被置。loop 读清后 `await a.steering.wait_for_input(secs, a.cancel)`:有货→record_steering+continue;超时→注入一条
`NexusPowerPrompts.wait_timed_out(secs)` 通知+continue(取消驱动的空返回则跳过通知,让顶部 cancel 边界中断)。wait 先于
stop=被请求的等待优先于收尾。**消费上报**:wait_for_input 经 `_take_one` 累积 consumed id(与 drain 同),WAIT 边界在
`record_steering(waited)` 后同样 `take_consumed()`+发 `TYPE_STEER_CONSUMED`——steer 进等待中 run 的消息也推 producer 游标。

## 2026-08-24(补)— wait 请求在 DRAIN 前**一次**读清(不跨 step 残留)

`wait_secs = a.wait.pending; a.wait.pending = None` 提到 **DRAIN 之前**执行一次,WAIT 边界只用本地 `wait_secs`。理由:若这步已有 steer 到达,非阻塞 drain 取走它并 `continue`——这**就满足了**等待(agent 求的是"等到输入",输入到了),所以请求绝不能存活到后续 step 再凭 stale intent 阻塞。上提读清是这条保证。回归锁在 `test_a_same_step_message_satisfies_the_wait_and_no_stale_wait_blocks_later`(secs=300,若残留则第二 mute step 阻塞、超 1s wall-clock 变红)。
