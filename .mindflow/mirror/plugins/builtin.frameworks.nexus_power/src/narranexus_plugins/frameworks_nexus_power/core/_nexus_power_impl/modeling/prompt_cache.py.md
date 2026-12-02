---
code_file: plugins/builtin.frameworks.nexus_power/src/narranexus_plugins/frameworks_nexus_power/core/_nexus_power_impl/modeling/prompt_cache.py
last_verified: 2026-12-02
stub: false
---

# modeling/prompt_cache — 缓存策略纯函数

loop 侧的 C2 半边:工具确定性排序(展开只尾部追加)、断点计划(前导 system 段+历史尾各一枚)。平台前缀字节稳定是平台侧里程碑,此处不越界。cache_hit_metrics 供成本透明(E5)。

## 2026-12-02 — 历史断点跳过每步尾巴

projector 每步重渲染的尾巴（计划 + 来源声明 + 回复规则）是末尾那段 system 消息。第二枚断点原来落在
`len(messages) - 1`，也就是尾巴本身：缓存的是每步都可能变的字节，历史反而没被任何断点覆盖。现在落在
尾巴之前的最后一条消息上（`conversation_end(messages) - 1`，边界定义在 [[projector]]；只有前导 system 段时不放第二枚）。尾巴在 Anthropic
线上的位置由 [[model_client]] 的 `_anthropic_messages` 保证。

## 2026-12-02 — 命中率分母用 `context_tokens`

`cache_hit_metrics` 分母 = 整段 prompt（含 cache_creation），桶互斥后不再重复计缓存读。
