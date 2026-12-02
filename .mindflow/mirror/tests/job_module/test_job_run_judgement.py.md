---
code_file: tests/job_module/test_job_run_judgement.py
last_verified: 2026-12-02
stub: false
---

# tests/job_module/test_job_run_judgement — 报错的 job run 何时算失败

走真路径：假 runtime client 只负责返回一个 `RunCollection`；判定（`_run_failed` / `_run_delivered`）、房间失败提示、
房间补发（`_deliver_to_origin` 不打桩，用真 `LocalMessageBus` 跑在测试库上）、`_finalize_job_execution` 写库全是真代码。
每个用例还插一行 `module_instances`，用它的状态判断 one_off 有没有完成、下游依赖有没有被放行。

覆盖：致命错误 → 失败、COOLING、计数 +1、房间收到失败提示；adapter 崩溃（recoverable、什么都没交付）→ 仍失败；
旁白文本 + 非回复工具 + recoverable 限流 → 仍失败，one_off 不完成（scheduled / one_off 两种）；回复工具调用后的非致命错误
→ 成功、计数归零、`last_error` 为「Recovered after delivery: …」、one_off 完成；房间 job 本 turn 已用 message_team 发帖后
出错 → 成功、房间只有那一条；房间里只有别的 turn 的帖子 → 仍失败并提示；房间 job 只调了 `notify_owner` 后 recoverable 出错 → 仍失败、COOLING、房间收到失败提示（证明跟着 origin 走）；`job` 来源的 handler 是 builtin.job 自己的注册（默认 handler 也认 `notify_owner`，不钉住则删掉注册测试照样绿）；交付后的 auth / 无额度 → PAUSED_NO_QUOTA；干净 run 不变；「Recovered after delivery」的 `last_error`
在下一次干净 run 后清成 None。

退回「输出文本算交付」的判定：旁白两例、回复工具两例（`last_error` 断言）、房间已发帖一例变红。退回 origin/dev
（只看 `is_error`）：回复工具两例、房间已发帖一例变红。
退回「回复工具无条件先短路」：房间只调 `notify_owner` 一例变红。把 builtin.job 的 `reply_tools` 改名：注册钉住一例、回复工具三例变红。
