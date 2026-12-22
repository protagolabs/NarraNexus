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
  没有 usage（0）就没有佐证、不续写（打一行 info 日志）。确认被切后还要看**推进**，按本步自己的文本（loop 在折叠前收集，
  不读合并后的账本消息）：去掉首尾空白后为空，或者是被续写那段文本（从请求里 `continued` 指向的消息取，即本步之前的内容）的
  子串，就不是推进 → None，按正常收工；这一步的文本（复读的那段）照样折进被续写的那条消息；纯文本就是回复时，用户会看到这段重复出现——它已经流式发给了 UI，留着才让存储的内容与 UI 显示的一致。规则刻意不设最小长度：能走到这里的 step 都用满了预算，若可见文本只有 `}` 这种回复里早已
  有的短片段，预算花在了别处，继续要也多半原地打转；短而新的片段照样续写。子串判断由 Python 的 `in` 完成，线性量级，只抓**逐字**
  复读：带计数器、大小写或空白变了的近似复读算新文本。推进不计次数；不停写新内容（含近似复读）的模型由上下文窗口兜底：输入涨到
  溢出后，默认压缩器只裁工具结果，纯文本续写链无可压缩，turn 以 CONTEXT_OVERFLOW 错误收尾（已交付过则非 fatal）。续写什么都没写
  出来，就是上面的零产出形状。
- 「实际发送的预算」与 model client 用同一个 `requested_max_tokens`，钉住的 `max_tokens` 原样胜出。
- usage 佐证只会**漏判**、不会误判：provider 不报 usage、网关悄悄把上限压到比我们请求的还低、或 usage 不含推理 token 而上限含，
  都读成「没被切」，按修复前的方式正常收工；不会把没被切的回复当成被切、往说完的回复后面再要一段。
- `action` 是 `CutAction` 枚举（与 `ErrorType` / `EndReason` 同一惯例）。

exhausted 的上报时机由 loop 决定（只在 turn 本要以 NO_MORE_ACTIONS 收工时），这里只给出错误文案。
