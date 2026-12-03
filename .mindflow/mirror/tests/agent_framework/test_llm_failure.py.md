---
code_file: tests/agent_framework/test_llm_failure.py
last_verified: 2026-12-03
stub: false
---

## 2026-12-03

钉住 `mentions_http_status`：SDK / 网关实际渲染的状态码形态（`Error code: 429`、httpx 的 `'503 Service Unavailable'` 与
`.../Status/504` 链接、aiohttp 的 `429, message=...`、`API Error: 503 {...}`、JSON `"code": 429`、句末 `HTTP 503.`、`http_502`、
`503s`、`401 token invalid`、紧挨中文的状态码——测试里写成 `\u` 转义）算；端口、字节数、token 数、时间戳、带日期的模型 id、
请求 id、小数、逗号分组数字里的同样数字不算。`test_status_groups_need_a_whole_status_code` 钉住 `marker_hit`：AND 组里的
`HttpStatus` 部件按整数状态码匹配（端口 50401 不中），字符串部件仍是子串。

## 2026-10-08（PR #410 review）

钉住：认证请求超时是故障不是坏 key（严格判定为 False，可重试）；带 401 状态或 SDK 认证异常类时仍为 True。

# 模型错误分类与脱敏

覆盖共享严格凭据判定、宽松鉴权判定及展示文本脱敏。真实鉴权异常、401/403、缺失
密钥仍识别；模块名、token 数量、请求标识不能误判。服务不可用或超时即使提到 API key
也不证明密钥被拒绝；明确鉴权状态码或 SDK 鉴权异常的优先级保持最高。
