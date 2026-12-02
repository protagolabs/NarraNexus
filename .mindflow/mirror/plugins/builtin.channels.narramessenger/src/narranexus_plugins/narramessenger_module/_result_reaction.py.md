---
code_file: plugins/builtin.channels.narramessenger/src/narranexus_plugins/narramessenger_module/_result_reaction.py
stub: false
last_verified: 2026-12-01
---

## 2026-12-01 — 新文件：文字轮结束后给入站消息贴一个结果表情

首版，下面各节即当前意图。

## Why it exists

NarraMessenger 上其他 agent 平台（Hermes、OpenClaw）会在用户的消息上贴 emoji reaction 表示处理结果，产品要求我们一致。
这是**渠道代码里的固定流程**，不是 agent 工具，模型不参与：一轮 dm / group_mention 文字轮结束后，agent 的 Matrix 账号对
**那条入站消息**发一个 `m.reaction`（`m.relates_to: {rel_type: m.annotation, event_id: <入站 event id>, key: <emoji>}`）。
入站 event id 就是 `ParsedMessage.message_id`（[[matrix_trigger.py]] 的 `parse_event` 用 `raw["event_id"]` 填它）。

本文件只放这个单元自己的东西，[[matrix_trigger.py]] 只负责接线（它已经 4000 多行）：
- `TurnOutcome`：`SUCCEEDED` / `FAILED`，枚举值就是 reaction 的 key（✅ / ❌）——emoji 只在这里写一次。`of(failed=...)`
  是两条运行路径共用的映射；`failed` 指「这个人没拿到可用的回答」（致命错误、回复没送达、错误标记 / 错误文案代替了回复），
  不是「见过错误帧」，判据在 [[matrix_trigger.py]]。
- `TurnReport`：一个只有 `outcome: Optional[TurnOutcome]` 的小载体，从「知道结果的运行路径」带到「负责发 reaction 的分发点」。
  `None` = 不发（熔断拒绝、被取消、没走到终点）。
- `reaction_content` / `reaction_txn_id`：线上格式与事务 id。
- `ResultReactions`：后台发送 + 在途任务的生命周期。

## 设计决策

- **事务 id 由 (event id, emoji) 决定**（sha256 截 32 位十六进制，前缀 `nx-reaction-`），不交给 nio 的随机 uuid4：nio 在一个
  请求内部的 429 退避重试、传输重试都复用同一个 txn id，homeserver 按 txn id 去重，所以重试不会出现两个 reaction。
  同一条消息的 ✅ 与 ❌ txn id 不同——但每轮只发一个，不会两个都出现。
- **不占 worker**：`react()` 是同步的，只 `asyncio.create_task` 然后返回；worker 立刻去写 inbox。`react()` 自己不抛异常：它在一轮的 `finally` 里被调用，抛出来会顶掉这一轮的返回值或原异常，所以调度失败（例如 event id 无法编码）只记一条 debug。任务登记在 `_tasks`，
  `add_done_callback` 负责摘除和兜底打点（发送函数本身吞掉了除取消以外的一切，回调里的 warning 只防意外崩溃悄无声息）。
- **有上限**：nio 对 429 无上限退避。上限由调用方每次传入（`react(..., timeout=)`），旋钮是
  `MatrixTrigger.REACTION_REQUEST_TIMEOUT_SECONDS = 10`，和 typing 的旋钮放在一起；10 秒比 typing 的 2 秒宽，因为 reaction
  只发一次、丢了就没了，typing 会续期。
- **发送委托给 trigger 的 `_send_cosmetic`**（注入的 `CosmeticSender`），不在这里重写一遍「live client + 超时 + 吞异常 +
  判响应类型」：typing 与 reaction 走的是同一段逻辑，见 [[matrix_trigger.py]] 2026-12-01 条目。因此 reaction 只发到
  **发送那一刻**的 live client（重连后新 client 接手），没有 live client 就跳过，绝不为它新建 client；nio 的
  `RoomSendError`（失败时返回而不是抛）、抛出的异常、超时都只打一行 debug，不写审计、不碰凭据。
- **停机**：`cancel_all()` 同步取消在途任务并把它们交还给调用方；`MatrixTrigger.stop()` 在摘空 `_clients` 之前（中间没有
  await）调用它，再和 typing 泵一起有上限地等它们结束，最后才关 client。停机之后才被调度的 reaction 找不到 live client，
  直接跳过。
- 没有 event id 或 room 的消息不发（debug 一行）；`parse_event` 正常总会给 event id，这是防御。

## 上下游

- 上游：[[matrix_trigger.py]] 的 `_run_text_turn`（文字轮分发）创建 `TurnReport`，两条运行路径在最后一步写入结果，
  分发点在 `finally` 里调 `react()`。
- 下游：nio `AsyncClient.room_send(room_id, "m.reaction", content, tx_id=...)`，经 `MatrixTrigger._with_live_client`。

测试：`tests/narramessenger_module/test_matrix_result_reaction.py`。
