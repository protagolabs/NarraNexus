---
code_file: tests/nexus_power/test_failed_tool_output.py
last_verified: 2026-12-02
stub: false
---

# 失败的工具调用仍把输出给模型

真 loop + 脚本模型 + 真 dispatcher + 真 bash，看下一次模型请求里的 tool 消息：非零退出、被 kill、超时都在 error 行
后带着命令输出（UI 的 tool_output 与之相同、仍标 failed）；setsid 进程占着管道时超时后的读取有界、不等它。
长输出（失败或成功）保头保尾、按字节不超上限、省略数加保留数等于原长，5MB 输出也一样；`_OutputCapture` 单测钉住
内存不随输出增长（`held_bytes`）、跨读取切开的字符完整、头尾切口不产生 U+FFFD、命令自己输出的 U+FFFD 保留。
非法 UTF-8（`0x80` 串、GBK 中文）两条路径：字符数不超上限、原始字节记账精确、编码后可超上限（关系被钉死）。
kill 后补读抛 OSError 时仍得到超时原因和已捕获输出。
守卫项：成功结果的 `as_text()` 与旧格式逐字节相同（bash 输出不超上限时也是），无 content 的失败仍只有 error 行，
MCP `isError` 的文本只出现一次。
