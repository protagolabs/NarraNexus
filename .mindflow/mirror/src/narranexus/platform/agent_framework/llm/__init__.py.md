---
code_file: src/narranexus/platform/agent_framework/llm/__init__.py
last_verified: 2026-12-07
stub: false
---

## 2026-12-07 — `helper_reply.py` 也负责"不带回复地描述失败"

`log_safe_error` / `validation_detail` / `reply_len` / `glued` 从 OpenAI 适配器搬进 [[helper_reply]]（四个调用方本来就
import 它），仍是公开成员、由 plugin wheel 直接 import，`__getattr__` 不变。SDK 专属的白名单留在 [[openai_agents]]。

## 2026-12-07 — 新增 `helper_reply.py`

helper 结构化输出的宽松解析策略（`parse_helper_reply` / `extract_json_candidates`），OpenAI 兼容阶梯、Anthropic /
CLI 两个 helper 后端和 skills 插件共用，所以放在本组而不是某个厂商适配器下（铁律 #9）。它是**公开**成员：
`builtin.llm_clients` wheel 里的 helper 和 skills 插件直接 `from ...llm.helper_reply import parse_helper_reply`，
与 `_prompt_probe` 那种"私有模块 + 本包惰性 re-export 一个调用"的情形不同，所以 `__getattr__` 不加分支，
"只有一个 re-export"的设计保持不变。意图与规则见 [[helper_reply]]。

## 2026-11-25 — 新增 `decision_model.py`

决策模型(对 state 回答 typed 是/否问题、返回概率)是与 helper LLM 不同的调用
形状,作为本组的一个原子操作单独成文件:厂商中立的客户端 + 每轮凭据解析。


## 2026-09-07 — 公开 `prompt_probe_emit`（批 6c，A2-1）

调用 prompt probe 的两个 helper 后端（anthropic / cli）自批 6b 起在
`builtin.llm_clients` 这个独立 wheel 里，却在 import `llm._prompt_probe`。
公开的是**那一行「记录这条 prompt」的调用**，不是 probe 本身——
probe 自己拥有文件 sink 和采样策略，仍然私有。
名字带上子系统前缀（`prompt_probe_emit` 而非 `emit`），因为在包级别 `emit` 说不清是谁的。
惰性 re-export：为了 `helper_sdk` 而 import 本包的人不该顺带把 probe 的 sink 造出来。

# agent_framework/llm/__init__.py — group anchor

Created in the 2026-07-24 agent_framework regrouping (61 flat files →
loop/ adapters/ llm/ providers/ + 2 cross-cutting root files). Atomic LLM operations — single calls, no agent loop: the
protocol-keyed helper factory (helper_sdk) with its anthropic/cli/gemini
backends, failure classification (failure), audio transcription
(transcription/), the decision-model client (decision_model) and the
helper-reply parse policy (helper_reply). (llm_api's empty leftover shell was deleted here —
embedding moved out long ago; zero imports remained.)
