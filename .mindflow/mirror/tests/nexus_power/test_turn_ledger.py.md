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
