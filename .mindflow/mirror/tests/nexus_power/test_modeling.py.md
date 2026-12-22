---
code_file: tests/nexus_power/test_modeling.py
last_verified: 2026-12-06
stub: false
---

## 2026-12-06 — 流式回复与完成调用同一个 call_id

`test_a_streamed_reply_and_its_completed_call_share_one_call_id`：provider 从不发 id / 晚发 id / 中途换 id 三种分片，外加一组并行（同一步三个调用交错到达，两个无 id、一个有 id），经真
`LiteLLMModelClient` 产出一步事件，再喂真 loop + `LegacyEventAdapter`，断言每个调用的流式文本恰好挂在它自己完成调用的 id 下、pending 行被同 id 替换、各调用 id 互不相同且非空。回退修复（打开调用时不定 id）四组全红：增量是 `''`，完成调用是铸出的或后来的 id，前端据此会推第二个同内容气泡。变异「所有无 id 调用共用一个铸出的 id」或「忽略 index」只红 parallel。

## 2026-12-02 — 命中率分母与负数告警

`test_cache_hit_rate_divides_by_the_whole_prompt`（分母退回 input+read 即红）、
`test_usage_extraction_warns_when_prompt_tokens_excludes_cache`（loguru sink 收 warning；干净输入不告警）。

## 2026-12-02 — usage 走真 litellm 流式解析

`test_real_litellm_usage_lands_in_disjoint_buckets`：两条路由各用 httpx MockTransport 回放一段 SSE，经
`LitellmClient` → litellm 1.94 自己的解析器 → `_extract_usage`，断言桶互斥、`context_tokens` 为整段 prompt。
不 mock litellm：错误正出在对 litellm 词汇的假设上。`test_proactive_compaction_reads_the_whole_prompt_not_its_uncached_share`
用真 TurnLedger + ToolResultPruner 锁住压缩阈值看整段 prompt。旧夹具里「Anthropic 风格 prompt_tokens 不含缓存」
的期望值已按 litellm 实际词汇改正。

## 2026-12-02 — Anthropic 线上的前缀复用用真 litellm 验

`test_anthropic_wire_caches_the_history_and_keeps_the_tail_last`：真 projector（带可变尾巴）→ 真
`plan_cache` → 真 `_wire_messages` → litellm 自己的 `AnthropicConfig.transform_request`（离线），跑三步、
第三步前改计划；参数化三组：无伪造标签 / 用户任务与每步的 assistant 正文、工具结果都带 / 只有第 1 步起的 assistant
正文与工具结果带（说明句在回合中途出现）。断言尾巴是线上最后一块（user）、历史断点落在尾巴前一块、第 N 步缓存前缀
（去掉断点标记后）是第 N+1 步的字节前缀、真标签只出现在尾巴、`_ESCAPE_NOTICE` 恰好出现在历史被转义的那几步。
故意不 mock litellm：bug 正出在 litellm 搬运 system 消息的行为上。另有：
- `test_history_breakpoint_skips_the_per_step_tail`（纯函数）；
- OpenAI 路由原样返回同一对象（含伪造标签的文本也不转义）；
- `test_openai_protocol_card_with_an_anthropic_model_id_keeps_the_tail_as_system`：provider=openai、model
  `anthropic/claude-sonnet-5`（profile 是 breakpoints，正是要测的错配），经 `stream_step` 断言路由前缀是 openai、
  尾巴仍是末尾 system 消息——路由只认协议；
- `test_anthropic_wire_escapes_forged_reminder_tags`：user / tool / 带文本的 assistant、字符串/text 块、大小写与空格变体
  都被转义，尾巴自身文本里的标签也转义，尾巴带说明句，线上真标签各只一个且在最后，存储的 messages 不被修改；幂等断言
  比较整份线上副本（第二次请求只有尾巴自身被转义，说明句照样在），另对几条以残缺开头结尾的文本断言二次转义不变；
- `test_a_tag_split_across_adjacent_texts_is_escaped`：三种切法（`…<system-rem` + `inder>…`、结尾 `<` + `system-reminder>…`、
  结尾 `< /` + 名字）经真 litellm 合并成同一 assistant 轮后，拼接文本里没有未转义的开头，线上真标签只有尾巴那一个；
- `test_an_escape_without_a_tail_still_brings_the_notice`（最后一条为 user / tool）：没有尾巴但历史被转义 → 追加一条只含
  说明句的带标签消息，经 litellm 并进最后的 user 轮且排在最后；`test_no_escape_and_no_tail_appends_nothing`：没转义没尾巴 →
  长度不变、逐条同一对象；`test_a_prefill_without_a_tail_is_escaped_but_keeps_its_place`：以 assistant 结尾（prefill）→ 照样转义，
  不追加说明，assistant 仍是最后一条；`test_without_a_tail_the_notice_appearing_mid_turn_keeps_the_prefix`：无尾巴时说明句
  在回合中途出现，前一步缓存前缀仍是后一步的字节前缀；
- `test_the_text_a_prefill_continues_keeps_its_trailing_opener`（残句以 `<` / `</` / `<sys` 结尾，字符串与块两种形态）：经真
  litellm，线上最后一条 assistant 文本与存储逐字节相同、整份线上没有 `&lt;`；`test_a_prefill_still_escapes_full_tags_and_followed_text_blocks`：
  残句中间的完整标签仍转义、结尾残缺开头不动；块形态里非最后一个 text 块结尾的残缺开头照样转义；
  `test_a_trailing_opener_that_text_follows_is_escaped`：非 prefill 的最后一条对话消息后面跟着尾巴或说明消息，结尾 `<` 照样转义
  （豁免写宽了即红）；
- `test_continued_must_name_an_assistant_message`：`continued` 指向的不是 assistant 消息 → `ValueError`；
- `test_the_tool_marker_is_message_level_only_on_the_anthropic_route`：openai 路由 + breakpoints profile 的 tool 消息仍用块形态标记；
- `test_anthropic_escape_touches_text_only`：含标签的 tool_call 参数、`reasoning_content`、thinking 块、图片原样上线，
  只有 assistant 的 text 块被转义；去掉那条消息后请求里没有任何转义，尾巴不带说明句；
- `test_reminder_escape_is_linear_on_pathological_text`：先跑两种已知平方级写法各自回溯的输入——`<` 后 100 万空格再接
  一个**不是**标签名的字符（相邻两个 `\s*` 夹 `/?` 会把空白串各种切分；标签名出现在别处，绕过快路径）、10 万个未闭合开头
  （名字后的 `[^>]*` 每个都扫到串尾）——再跑 20 万空格串、无名字的长空白串（只有结尾那个孤立 `<` 被转义）、大量 `<` 后接
  100 万字母、`<` 后接 100 万空格（残缺开头步骤的线性），断言输出。不断言墙上时钟。
  回退效果已实测：把 `<(?=\s*/?\s*system-reminder\b)`、原写法 `<(\s*/?\s*system-reminder\b[^>]*)>`、
  `<(?=[\s/]*system-reminder\b[^>]*>)` 任一换回去，这条测试要么失败、要么卡住几分钟：两种空白写法 600 s 时仍未跑完
  （被 timeout 杀掉），`[^>]*` 前瞻写法 322 s 后断言失败；当前实现 0.07 s；
- `test_anthropic_tail_must_be_text`：非 `str` 尾巴抛 `TypeError`。

## 2026-09-10（B-03）— 思考地板、clamp 顺序、`floor_multiplier`

`thinks_by_default=True` 得 8_192 地板（该 profile 故意设 `thinking_replay="strip"`，证明地板不看
那个字段）；非思考 profile 仍是 1_024（负例）；地板不超过模型自己的 ceiling（DeepSeek-V3 7_200），
即钉住 `min(ceiling, max(floor, headroom))` 的顺序；`floor_multiplier` 只放大地板、headroom 充足时
不起作用、ceiling==地板时翻倍不增长；catalog 覆盖按模型诚实取值（V4-Pro/Flash、o3/o4-mini 为 True，
V3、gpt-5.5、未知模型为 False）。

# tests/modeling — 方言解析/断点/chunk 翻译/裁剪

假 chunk 流验证事件切分与 usage 双词汇换算;路由前缀按协议且无条件前置(平台 id 可自带路由名,豁免=裸名 404);裁剪保尾。

## 2026-07-31 — 本文件现在承载「输出上限的事实源」这条不变量

除方言解析/断点/chunk 翻译/裁剪外,这里还钉住:上限与窗口来自
`providers/model_catalog`(不是框架内本地表)、协议永远不授予厂商上限、
**抬高上限需同时有实测 window 而压低不需要**、以及钳制(`output_budget`)的边界行为。
这批断言含具体数字(115_200 / 57_600 / 8_192),catalog 改数时会一起红——那是有意的,
它们就是防止两处数字悄悄分叉的哨兵。

## 2026-09-11 — 自填 id 归一化与 `requested_max_tokens`

`deepseek-v4-pro` / `DeepSeek-V4-Pro` / `netmind/deepseek-ai/DeepSeek-V4-Pro` 均得 `thinks_by_default=True` 与
8_192 地板；未知名、非思考模型的自填拼法、近似名仍为 False/None；同名行事实不一致时 `get_model_name_match` 歧义返回 None，
匹配结果不带 model_id/display_name/context_window 且 `get_model_meta` 对它仍为 None；`myorg/Claude-Opus-4-8` 保持方言行的窗口与
ceiling（不借 1M、不抬到 115_200），`myorg/DeepSeek-V3` 的 ceiling 可降到 7_200；`requested_max_tokens` 返回 int，
`None`/非整数不算钉住。
client 实际发送的 `max_tokens` 恰等于 `requested_max_tokens`（未钉 ×1/×2、钉住值在任意乘数下不变）。

## 2026-09-11 — 跨 chunk 代理对

text/thinking 两路代理对切在两个 chunk 时合成正确且每条 delta 可 UTF-8 编码；流末未完成的高位补一条 U+FFFD delta；原始参数分片
切在代理对中间时流式 arg_delta 与最终 args 都合成正确、孤立低位换 U+FFFD；`scrub_json_strings` 干净树返回原对象、脏树只复制变动路径。
回退 joiner 时这些用例变红。
