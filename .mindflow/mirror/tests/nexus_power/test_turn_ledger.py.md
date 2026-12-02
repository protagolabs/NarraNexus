---
code_file: tests/nexus_power/test_turn_ledger.py
last_verified: 2026-12-02
stub: false
---
# tests/turn_ledger — 账本不变量

配对/seq 单调/usage 累计/打断合成/压缩替换留史/resume 续 seq。

## 2026-12-02 — 续写折叠

紧跟纯文本 assistant 的 step 折进那一条（文本追加、reasoning 按序以空行隔开、调用挂上）；续写尝试中途断掉被 `discard_step` 丢弃时，
它要续写的残句原样保留；带 tool_calls 的消息（哪怕结果还没回来）永不被延长。

## 2026-12-02 — 断流片段

`discard_step` 交回被丢的 `(text, thinking)`，丢弃本身不变（没有消息、没有挂起调用）；`keep_fragment` 把它提交成带 CoT、不带
调用的纯文本消息，续写那一步（文本、CoT、调用）折进同一条。`keep_fragment` 在还开着 step（有文本或有调用）或文本空白时
断言失败。
