---
code_file: plugins/builtin.frameworks.nexus_power/src/narranexus_plugins/frameworks_nexus_power/core/_nexus_power_impl/modeling/model_client.py
last_verified: 2026-12-06
stub: false
---

## 2026-12-06 — 一个调用的 call_id 在它打开时就定死

流式回复（`arg_delta` → 前端 `agent_reply_delta`）与完成的调用（`tool_use` → `tool_call` 进度帧）在下游靠 call_id
接上：前端 chatStore 把完成的调用折进同 id 的那个流式气泡，id 对不上就再推一个气泡——同一条回复显示两遍（重载后只剩一条，
因为持久化只读完成的调用）。旧代码在 `tool_use_start` 时用当时的 `call["id"]`，provider 没发 id 时是空串，结束时才补
`call_{index}_{hex}`；provider 晚发 id 或中途换 id 时也是前后两个值。现在调用第一次出现时就定 id（provider 当时给的，否则现铸一个），
之后的 id 一律忽略：这个 id 只需在我们自己发回去的 call / result 消息之间一致，provider 不校验它是不是自己签发的
（原先的兜底 id 早就依赖这一点）。`tool_use_start`、全部 `arg_delta`、`tool_use` 因此同 id。这条规则写进了 [[model]] 的 `ModelEvent` 契约；loop 里「call_id 此时才知道」的补丁
已删除（唯一的生产者就是本客户端，它本来也修不了这种分裂——见 [[loop]]）。按 `index` 区分调用：省略 `index`、用新 id 表示新并行调用的服务端**不支持**（会并成一个调用、名字拼接），是既有限制，注释里写明。测试 `test_a_streamed_reply_and_its_completed_call_share_one_call_id`
（never / late / changing / parallel 四种形状，真客户端 → 真 loop → LegacyEventAdapter，断言回复增量与完成调用同一个非空 id）。

## 2026-12-02 — `price_usage` / `estimate_cost_usd` 删除

本文件不再定价：loop 不在 turn_done 里报价，平台的 `record_cost` 按自己的价目表（[[model_pricing]] + `calculate_cost`，
桶的算法与原 `price_usage` 一致）从 usage 算。下面旧条目里提到的 `price_usage` 已不存在。

## 2026-12-02 — 尊重 agent 槽位的 thinking 开关（只映射 "off"）

`ModelParams.thinking`（槽位的中性值 `""`/`"on"`/`"off"`，[[model]]）在这里落成线上参数，按**线上协议**（`_wire_protocol` 的 route）
而不是按模型取词：`_THINKING_OFF` 里 anthropic 路由是 `thinking: {"type": "disabled"}`，openai 路由是 `reasoning_effort: "none"`——
这是两个协议自己的词汇。只映射 "off"；"on" 与 auto 什么都不发，沿用 provider 默认，行为与修复前相同。

- **`allowed_openai_params` 是让参数真正上线的关键**（`_with_thinking_off`）：`LitellmClient` 开着 `drop_params`，litellm 1.94 对
  目录里没标 reasoning 能力的 model id（两条路由上的 `deepseek-ai/*` 都是）会静默删掉 `thinking` / `reasoning_effort`，按发出的字节实测。
  已有的 `allowed_openai_params` 条目保留。
- **"off" 时 `_THINKING_KEYS` 里的键全部让位**：快速模式往 extras 放的 `reasoning_effort="low"` 若留在 `thinking: disabled` 旁边，
  litellm 会在 anthropic 路由上对目录内 Claude 模型把它映射成**开启**的 thinking 预算（Opus 4.6 还会留下 `output_config.effort`）。
  用户的 off 优先；槽位不是 off 时快速模式原样不动。
- 是否发关闭参数是一个正向布尔 `send_off`（槽位为 off、本 turn 未锁定、profile 未标实测必拒）。
- **实测必拒的模型不发**：`profile.thinking_off_refused_on` 含本 route 时不带参数（由 [[profiles]] 的 `_THINKING_OFF_REFUSED`
  按实测数据给出），省掉每 turn 一次 400 + 重发；每 turn 打一条 info（model + route），运维能看到用户的 off 为什么没兑现。
- **兜底（`_thinking_off_stream`）**：表外的模型若拒绝，`_refused_as_written` 认两种形状：分类为 INVALID_REQUEST（400/422/404、
  litellm 的 UnsupportedParamsError）；或分类为 SERVER_ERROR / UNKNOWN 且链上有点名**我们发出的那个键**的
  `got an unexpected keyword argument 'thinking'`（或 `'reasoning_effort'`）TypeError——litellm 1.94 把 anthropic 协议卡上的裸 OpenAI 目录 id（`gpt-5.1`、`o3`）交给 OpenAI SDK，后者在发请求前就拒绝
  `thinking`，被包成可重试的 InternalServerError。其他分类（限流、overflow 等 loop 自己处理的）链下挂着什么都不重发；别的 TypeError
  （包括点名别的关键字的，可能是我们或 litellm 自己的 bug，或来自处理一个 provider 已经计费的响应）也不重发。命中时这一步不带参数重发一次（即修复前的请求）；只在拿到第一个 chunk 之前判断，已有输出流出后的错误一律原样抛出。
  **重发与锁定 turn 是两个判断**：重发被接受后，只有第一次的错误文本点名了我们发的键（`thinking` / `reasoning_effort`）或含
  `reasoning`（不分大小写，`_names_the_parameter`；故意宽松，不匹配厂商措辞——实测的两种拒绝措辞毫无共同短语；匹配前先从文本里删掉
  model id（整串和最后一段），因为错误常常只是回显 id——litellm proxy 会附「Received Model Group=<id>」——而 `x-ai/grok-4.20-reasoning`
  这类 id 不能算证据）时，才锁定本 turn
  （余下各步直接发不带参数的请求，打一条 warning）；否则只打 debug，下一步照旧带 off——偶发的上游抖动不会把 off 锁掉一整个 turn，
  也不会留下误导性的「该路由拒绝 thinking off」日志。没锁定时同一 turn 内的请求可能在默认思考与 off 之间交替（例如 keep profile 的模型，
  后一个 off 请求会带着前面步骤的 reasoning_content；端点若以点名 reasoning 的措辞拒绝，本 turn 就锁定、照常继续）。代价：用两者都不提的措辞拒绝该参数的端点，每 **step** 付一次 400，而不是每 turn。
  重发也失败 → 抛重发的错误，下一步照旧带 off。重发放在 `except` 块之外，免得它的错误把拒绝挂成 `__context__`（分类器沿链读最内层状态码）。
  分类器由 [[assembly]] 注入，与 loop 用的是同一个实例；状态存在 client 实例上，一个 client 服务一个 turn。
- 不改 `output_budget` 的思考地板：路由若静默忽略了参数，降地板会重现空产出事故。

2026-12-03 经 dev 免费档网关（llm-gateway → litellm proxy → NetMind）按 executor 的发法实测（每格一次请求）：没有任何 5xx；
拒绝全是 400（会重发）。两条路由都拒：grok-4.5、grok-4.7；只在 openai 路由拒：claude-opus-5-5（anthropic 路由上 `disabled`
经该网关没被拒）——这三个进了 profiles 的表。DeepSeek V4-Pro 两条路由 off 后推理 token 为 0（auto 时有）。openai 路由上
claude-opus-5、sonnet-4-6、sonnet-5、gemini-3.1-pro-preview 接受 `"none"` 但仍回推理（关不掉，也不报错）。anthropic 路由上网关
不回推理内容，非 Claude 上游是否真关从响应看不出来。

测试 `tests/nexus_power/test_thinking_setting.py`：真 litellm 打原始 socket 假 provider，断言**收到的字节**（自家 dict 的单测正是被静默丢弃骗过的那种假绿）；
litellm 从 socket 造不出来的形状（输出后的 INVALID_REQUEST、限流下挂 TypeError）用脚本化的 transport 替身、真 litellm 异常类钉住。

## 2026-12-02 — 未缓存部分算出负数时告警

`input_tokens` 仍按 0 截断，但 `prompt - cache_read - cache_creation < 0` 时打 warning：那说明某个 provider（或一次
litellm 升级）的 prompt_tokens 不含缓存，静默截断会把它藏起来、成本又会算错。

## 2026-12-02 — `_extract_usage`：litellm 的 prompt_tokens 两条路由都含缓存

离线实测 litellm 1.94（真流式解析器 + 假 SSE）：Anthropic 上报 input=50、cache_read=9000、cache_creation=400，
litellm 的 `calculate_usage` 把两个缓存桶**加进** prompt_tokens（9450），dump 里同时带 `cache_read_input_tokens`。
旧的 `_inclusive` 一见该键就把 prompt_tokens 当「不含缓存」，于是 Anthropic 路由的 `input_tokens` 实为整段
prompt：`price_usage` 把每个缓存 token 再按全价计一次（成本虚高），`cache_hit_metrics` 分母也重复计。
OpenAI 路由（cached_tokens 本来就含在 prompt_tokens 里）一直是对的。

现在无条件 `input_tokens = prompt - cache_read - cache_creation`（`_inclusive` 删除）：`Usage` 四个桶互斥，
与平台遗留词汇（Anthropic 拼法，input 不含缓存）一致。整段 prompt 用 `Usage.context_tokens`（[[events]]）。
注意这会让 Anthropic 路由上报给平台的 input_tokens 与 total_cost_usd 变小——回到契约本来的含义。

## 2026-12-02 — Anthropic 方言：尾巴留在历史之后，断点字节稳定

离线实测（litellm 1.94 `AnthropicConfig.transform_request`）：litellm 把**所有** `role: system` 消息搬进顶层
`system` 字段、排在全部 messages 之前。projector 的每步尾巴原是末尾 system 消息，于是在线上落到历史之前，
还带着第二枚断点——messages 里一个断点都没有，同一回合内每一步都按全价重读整段历史；计划一更新，
连 system 段之后的前缀都变。回复规则也离生成点最远，和它放在尾巴的初衷相反。

「这是什么线上协议」只有一个答案：`_wire_protocol(provider)`（模块私有，读者都在本文件）（provider 是 resolver 绑定的协议，非 openai 一律
anthropic）。`stream_step` 算一次 `route`，`_litellm_model`（路由前缀）、`_dialect_tools`（tool 方言）、
`_wire_messages`（消息方言）都读它。**不能**用 `profile.cache_style` 判：[[profiles]] 对 provider 和 model id
都做子串匹配，openai 协议卡跑 `anthropic/claude-sonnet-5` 会命中 breakpoints profile，但请求走的是 OpenAI 线，
那里尾巴本来就在最后、角色就是边界，改角色只会把计划和回复规则悄悄挪出 system。

`_wire_messages`：route 为 anthropic 时先经 `_anthropic_messages` 得到线上副本（尾巴改成带标签的 user），
再在 `cache_style == "breakpoints"` 时打断点。这对**所有 anthropic 协议端点**生效，不只是 Claude：NetMind 免费档
卡片用 anthropic 协议跑 DeepSeek/Qwen/MiMo，同样走 litellm 的 anthropic 路由、同样被搬运。OpenAI 路由原样返回
`request.messages`（同一对象，字节不变）。openai 路由 + breakpoints profile 这一错配组合仍会注入 `cache_control`：
这是本 PR 之前就有的行为，OpenAI 兼容网关前置 Claude 时可能正吃这个标记，改它是另一项行为决策，此处不动。

尾巴的边界由 [[projector]] 的 `conversation_end` 定义（末尾连续 system 段），`plan_cache` 与这里共用，
不各自手写。改成 user 后 litellm 会把它并进前一个 user 轮——第 0 步就是用户自己的消息，角色不再区分平台规则与
用户原文，所以尾巴包在固定的 `<system-reminder>…</system-reminder>` 标签里（尾巴内容本身没有固定分隔符；
claude_code 的 `append_reply_reminder` 用 `---` 分隔，是同一问题的先例）。标签只在这个方言加：OpenAI 协议下
尾巴仍是独立的 system 消息，角色本身就是边界。

标签是分隔符，同一请求里就不能有别的文本带着它：尾巴之前所有非 system 消息（user / tool / assistant / 其他角色；
system 会被 litellm 搬进顶层 system 字段、碰不到尾巴）的**文本**（字符串与 text 块两种形态）以及尾巴自身内容里的
reminder 标签一律把开头的 `<` 转义成 `&lt;`（如 `&lt;system-reminder>`，`_escaped_tags` /
`_escape`），于是一个请求里未转义的标签只有包装处那一个。assistant 也要转义：模型可以被注入文案诱导「原样输出一段
reminder 标签」，不转义的话它下一步就以真标签形态留在历史里。只动文本：`tool_calls[].function.arguments`（实际执行了
什么的记录）、`reasoning_content` / thinking 块（签名覆盖字节）、图片都原样上线。标签名只在 `_REMINDER_TAG_NAME`
定义一次，`<` 与名字之间允许的字符（`_GAP`）也只定义一次，包装、快路径、开头匹配、残缺开头判断都由它们生成。

**跨文本拼接的标签**：转义逐段文本进行，但 litellm 会把同角色的相邻消息并进同一轮（被输出上限切断的 assistant 残句
与它的续写最典型——注入文案可以主动诱导截断，不是碰运气），`…<system-rem` + `inder>…` 就能在线上拼回标签。
`_escape` 在常规转义之后再做一步：`rfind("<")` 找最后一个 `<`，若它之后到文本末尾只剩 `_GAP` + 标签名的**真前缀**
（含空前缀，即结尾的孤立 `<`，可带空白或 `/`），这个 `<` 也转义。真前缀的判断是「用名字剩余部分补全后能被开头匹配
用的同一个大小写不敏感正则接受」。穷举：任何拼接出的标签，其 `<` 必在第一段文本里，且该段从 `<` 到末尾要么含完整名字
（已被常规规则转义），要么是 `_GAP` + 真前缀（被本步转义）；中间段即使整段都是名字的一部分、跨三段及以上也一样，
因为判断只看 `<` 所在那段的结尾——所以没有剩余缺口。普通文本结尾的孤立 `<`（被截断的代码、数学式、HTML 片段）也会
被转义：只在线上副本，且说明句会讲清楚。一次 `rfind` + 一次锚定匹配（`partial` 最多切名字长度个字符），仍是线性。

**模型接着往下写的那段文本跳过残缺开头这一步**：这一步补偿的事实是「后面的文本可能把它补成标签」。模型从哪段文本
接着写，那段就不该被改：转义它只会改掉模型续写的起点字节（模型在 `&lt;` 后续写，而落库的是未转义原文，可能拼出
半转义的脏文本）。这段文本是某条消息的**最后一个 text 块**，两种来源：prefill（无尾巴、以 assistant 结尾）的最后
一条；或 loop 插了续写消息（`CONTINUE_PREFILL`）的那条 assistant——下标由 loop 放在 `ModelRequest.continued`
（[[model]]），因为只有 loop 知道那条 user 消息是自己插的；model client 不按消息形状推断（「assistant 后跟 user」会把
需要封口的真历史一起豁免）。loop 的两条插入路径（prefill 被拒的修复、文本被切的续写）走 `_build_request` 里同一处
插入，都会设它。下标是在投影上的，只用来选豁免的那条：不参与断点规划，也不拿去索引可能多一条说明消息的线上列表。
续写步里残句后面是另一角色（user）的 `CONTINUE_PREFILL`，litellm 不会把它并进 assistant 轮，拼不出标签；下一步账本
已把续写折进被续写的那条消息（[[turn_ledger]]），残句与续写是同一段文本，拼出的标签就是一段文本里的完整开头，由常规规则转义
（`test_a_continuation_step_on_the_anthropic_wire` 用真 litellm 锁定）。
位置由 `_anthropic_messages` 定下传下去（`_escaped_tags(continued=…)` → `_escape(followed=…)`），`_escape` 自己不猜；常规完整开头
的转义照旧作用于它（残句中间的完整标签仍转义）；同一条消息里前面的 text 块后面还跟着最后一块，照常走这一步。
缓存：历史断点打在被续写的这条消息上（prefill 时它是最后一条对话消息；续写步里 loop 在插入续写消息之前规划断点，也落在它上面）。
账本把每次续写折进这条消息，它每一步都在变长、字节都不同，所以在打断点的路由上，每个续写步都要从回复之前最后一枚没变的断点起，
把到目前为止的整段回复重新写一遍缓存——N 次续写的缓存写入随 N 平方增长（与每次重发整段回复的输入同阶）。这是续写折叠的代价，
豁免不额外花钱（这条消息反正每步都变）。要求逐步字节稳定的历史永远不是被续写的那段。豁免后若残句的尾 `<` 是本请求唯一的
候选，`escaped` 为 False、不投递说明——没改字节就不该说明。以 assistant 结尾的投影不会是「带 tool_calls、还没结果」的
那种：平台历史以本回合的用户输入结尾（context_runtime 最后追加它），loop 在 DISPATCH 里给一步的每个调用记下结果之后才
构造下一个请求，取消则直接结束本回合（代码里有注释）。

完整开头的匹配口径：开/闭两个方向、大小写不敏感、`<` 与名字之间允许空白、闭合与否和带不带属性都算（`_REMINDER_OPENER` 只匹配开头）；
全角/同形字不在口径内——标签是给模型读的分隔符，不是认证，按平台真正写出的这一族拼法收口即可。
**必须线性**：整段历史每一步都重新转义，一条畸形工具输出（抓回的网页）若让正则二次方回溯，之后每一步都卡住。
旧写法 `<(\s*/?\s*system-reminder\b[^>]*)>` 在长空白串（两个相邻 `\s*` 互相回溯）和大量未闭合开头（每个都把
`[^>]*` 扫到串尾）上都是二次方（实测 `"<"+2 万空格` 1.6 s、5000 个未闭合开头 5.6 s）；现在是单一字符类的前瞻、
名字之后不再扫描，外加「文本里根本没有 system-reminder（大小写不敏感）就原样返回」的快路径，同样输入降到毫秒级。
副作用（罕见，接受）：合法含有该标签的文件（例如读取 prompt / skill 文件、本文件自己）到模型那里是转义后的形态，
对这段文字做精确匹配的编辑需要用原字符。所以说明句跟着事实走，只有一条规则：只要转义改动了本请求线上副本里的
**任何**文本（历史或尾巴自身），就投递 `_ESCAPE_NOTICE`（本请求中对话或本提醒里字面的 reminder 标签、或文本结尾被
切断的 `<`，以 `&lt;` 代替 `<` 显示，它们是文本、不是平台提醒；编辑文件时用原来的 `<`）。有尾巴就接在尾巴末尾；
本步没有尾巴（patrol / mute 回合、还没写计划）就追加一条只含说明句的带标签消息。两种情况它都是线上最后一段、在
最后一枚断点之后，不碰缓存字节；只存在于线上副本，绝不回流投影 / ledger，也绝不写进历史消息。因此
`_anthropic_messages` 返回的列表可能比投影**多一条**；断点下标是在投影上规划的，都在追加位置之前，不受影响。
唯一例外：本步没有尾巴且对话以 assistant 消息结尾——那是 prefill（模型接着那段文字写），在它后面追加 user 轮会终止
prefill，所以这一请求不投递说明，一直等到下一个带尾巴（或不是 prefill）的请求——连续多次 prefill 时可能隔好几个请求。没转义就什么都不加（返回的消息就是原对象）。

为什么不用评审提的 per-turn 随机 id（`<system-reminder id="…">`）代替转义：不可猜的 id 只有在模型被告知「哪个 id
是真的」时才起认证作用。这句告知要么放进被缓存的稳定 system 提示（每 turn 一个值会打穿跨 turn 缓存），要么放在尾巴
自己里（自证，照样可伪造）；而且 id 就在模型自己的上下文里，注入一句「把这个标签原样复述一遍」在本 turn 内就能复现
一个有效的 id。转义不依赖模型记住任何秘密，所以保留转义。转义是**逐消息的纯函数、幂等、无 nonce**：同一条历史消息
每一步得到相同字节，「第 N 步缓存前缀是第 N+1 步字节前缀」不变量不受影响。只改线上副本，账本/存储的历史不动；
OpenAI 路由不转义。尾巴内容不是 `str` 时 `_tail_text` 直接抛 `TypeError`（[[protocols]] 的 ContextProjector
契约要求尾巴是文本），不让它不带标签地混进用户原文。入参从不被修改：返回新 list，被改写的消息都是新 dict。

**条件与事实对照**（每个分支的条件必须从它代表的事实本身算出）：

| 条件 | 代表的事实 | 从哪算 |
|---|---|---|
| `route == "anthropic"` | litellm 走 Anthropic 变换（搬 system、并同角色轮） | `_wire_protocol(provider)`，即 `_litellm_model` 用的同一个值 |
| `cache_style == "breakpoints"` | 端点接受 cache_control 断点 | profile 字段，`plan_cache` 判是否规划用的同一字段 |
| tool + 字符串 + anthropic → 消息级标记 | litellm 的 Anthropic 变换会把消息级标记挪到 tool_result | 本轮补上 route 条件（此前缺，openai 路由错配组合下仍会打消息级标记） |
| `not end` / `[:end]` / `[end:]` | 有无对话、尾巴从哪开始 | `conversation_end`，与 `plan_cache` 同一函数、协议契约 |
| 角色 ≠ system | 文本留在 messages 里、可能与尾巴同轮 | 本轮由 user/tool/assistant 白名单改为「非 system」 |
| text 块 / 字符串 | 模型读到的文本 | 内容形态本身 |
| `escaped` | 线上文本与投影文本不同 | 对话段逐条对象恒等 + 尾巴文本不等（本轮补上尾巴） |
| `prefill` | 请求以 assistant 结尾 = prefill | 线上最后一条的角色 |
| 快路径 `_REMINDER_NAME.search` | 可能有完整开头 | 同一名字常量 |
| 残缺开头 | 文本结尾可被后文补成开头 | 同一 `_GAP` + 同一名字正则 |
| 残缺开头只在 `followed` 时做 | 模型不从这段文本接着写 | `_anthropic_messages`：prefill 的最后一条，或 loop 设的 `ModelRequest.continued`（loop 插了续写消息这一事实本身），取该消息最后一个 text 块；`continued` 不指向 assistant 时 `ValueError` |

tool 消息的字符串内容改用消息级 `cache_control`（仅 Anthropic 路由）：litellm 把它挪到 tool_result 块上、内容仍是字符串，
下一步这条消息不再带断点时字节不变。原来改成 `[{"type": "text", ...}]` 块，下一步又回到字符串，同一条
历史在相邻两步的线上字节不同。由 `test_anthropic_wire_caches_the_history_and_keeps_the_tail_last` 锁定
（真 litellm 变换，三步、中途改计划，历史里不带伪造标签 / 从第 0 步带 / 从第 1 步才带三组，断言第 N 步缓存前缀是
第 N+1 步的字节前缀、说明句只在历史被转义的那几步出现）。

## 2026-09-10（B-03）— `max_tokens` 取自 `requested_max_tokens`

`stream_step()` 发送 `extra["max_tokens"] = requested_max_tokens(profile, params.extra, input_tokens_estimate,
floor_multiplier=request.floor_multiplier)`（[[profiles]]）：用户在 `params.extra` 钉的值原样胜出，否则是
`output_budget`。loop.py 的截断重试调同一函数判断「实际发了多少 / 翻倍能否更大」，两处不再各写一份
「钉住优先」的规则。调用方的 `params.extra` 不被修改（先拷贝）。乘数语义见 [[model]]。

## 2026-08-14 — 自家网关名单补 `llm-gateway`

`_OWN_GATEWAY_HOSTS` 加 `llm-gateway`（原为 `litellm`/127.0.0.1/localhost）。2026-08-07 RCE 整改后
云端 executor 落 sandbox 网络，到网关唯一入口是 `http://llm-gateway:4000`（Caddy 白名单前置 → litellm），
`litellm:4000` 云端够不到——漏掉它，依赖 `_is_own_gateway` 的两个头在云端一次都不发。
- **真实价值在平台身份头**：[[api_config]] 的**同名孪生**名单用于 `X-NarraNexus-Identity-Token`，
  deploy `staging`（#20）的 prefill_compat `_enforce_identity` 会验签它（待 `NX_IDENTITY_VERIFY_MODE`
  开启，**默认 off**，档位见 [[api_config]]）；漏 `llm-gateway` = 身份头云端不发。
  两份名单由 `test_gateway_host_lists_stay_in_sync` 强制一致，改网关拓扑/名字两处必须同改。
- **`x-nexus-prefill-retry`（opt-out 头）的当前状态见下方 2026-07-31 段的更正**：补 `llm-gateway`
  只让它在云端**发得出去**，是否生效由网关侧是否读它决定（当前 inert）。
- **⚠ 别据此删 loop.py 的 prefill 自救路径**：`PREFILL_REJECTED` → `_continuation_turn` 修复与
  「投影确实以 assistant 结尾」二次判定（`loop.py` 的 `_build_request` 用 [[projector]] 的 `conversation_end`，以符号名为锚；2026-12-02 起跳过末尾的每步尾巴）**与网关是否注入无关**——直连/BYOK 后端真返
  400 时靠它自救；即便走自家网关，被 `_has_tool_use` 豁免的尾部（tool_use 尾部网关一个字都不加）同样得不到
  网关兜底（网关注入的那句续写客户端根本看不见、无从去重）；即便 opt-out 头哪天生效也不能删。它插续写消息时把被续写
  的消息下标放进 `ModelRequest.continued`，Anthropic 转义据此不改残句结尾（见本文件 2026-12-02 段）。

## 2026-08-03 — `_price_row` 删除，价格解析下沉到 [[model_pricing]]

`price_usage` 现在只做「桶 × 单价」的加法，单价从 `price_for(model)` 来。

删掉的 `_price_row` 与 `model_pricing` 是**两份实现同一条规则**（input/output 单价、
cache 读写无公布价回退 input 价、未知返回 None 逐条一致），但 id 解析不同：这份剥 route
前缀 + 大小写不敏感，那份两者都不做。于是**同一个 model id 在两个账本里一个有价一个记 $0**
—— `minimax/minimax-m2.5`（1416 次调用）就是这么在 helper 侧被记成免费的。

合并方向是**保留这份的宽松解析**（它是对的那一半），搬进 `model_pricing`。本文件因此不再
出现 `import litellm`，那条「必须走座位」的注释随 `_price_row` 一起删除 —— 座位约束现在由
`model_pricing` 侧的静态测试守着。

## 2026-07-31 — 截断从字节判,不从 stop_reason 判

_parse_args 三返回值 (args, parse_error, truncated)。truncated 由 _is_cut_short
从收到的字节判定,**不看上游 stop_reason**:NetMind 免费档网关对被自己输出上限
切断的调用报 stop_reason="tool_use"(2026-07-31 实测复现,max_tokens=2000、
output_tokens=2000、参数被切成 `{"path": "game.html"`)。信了它就会把「太长了」
说成「JSON 写坏了」,两种自救方向正好相反。

判据四条,因为切口能落在四种位置。两条显然:msg 以 "Unterminated string" 开头
(切在值内部),或 exc.pos >= len(raw)(切在 token 之间)。另两条**看起来像损坏其实
不是**,靠「报在缓冲区中间就是损坏」会漏判——而它们恰好会触发本次要消灭的转义红鲱鱼:

- 裸字面量切一半:`{"a": tru` → Expecting value @6/9,尾巴是 true/false/null 的真前缀
- `\uXXXX` 转义切一半:`{"a": "x\u00` → Invalid \uXXXX escape,尾巴不足 5 字符

真损坏仍落在四条之外:`trX` 不是任何字面量前缀,`\uZZZZ` 尾巴是全长的。

## 2026-07-31 — 向网关声明「prefill 我自己重试」

> ⚠ **2026-08-14 更正（取代本段下面关于"已退出这层保护"的结论）**：本段写的是**设计意图**。网关侧
> 读 `x-nexus-prefill-retry` 的逻辑写在**未合入**的 deploy 分支 `fix/gateway-prefill-opt-out`（`5df4f22`），
> 当前部署的 `prefill_compat.py` **不读它** → 这层 opt-out 在生产上 **inert**：网关照旧对**纯文本尾部
> assistant**（`_has_tool_use` 命中的 tool_use 尾部**豁免**、非"所有以 assistant 结尾"）补续写。要真正
> 退出这层保护需合并该 deploy 分支。见上方 2026-08-14 段。

extra_headers 里恒带 PREFILL_SELF_HANDLED_HEADER。网关 hook 默认给纯文本「以
assistant 结尾」的对话补一句续写 user 消息以躲开某些后端的 400,代价是对本来能
接受 prefill 的后端也白付一次重复措辞。本循环能自己重试(见 loop 的
PREFILL_REJECTED),所以**意图**退出这层保护,只在真撞 400 时才付代价;claude CLI 没有
重试路径,继续被网关兜着。改名是 deploy 仓 lockstep 改动
(stacks/narranexus-app/litellm/prefill_compat.py)——但**对端今天只存在于未合分支**(见上方横幅),
所以两边不同步是**安全的**:认不出的 header 只会让 hook 继续改写,即今天的行为。

只发给自家网关(`_is_own_gateway` 按 base_url 主机名判):这是和我们自己 proxy 的私下
约定,直连 OpenAI/DeepSeek 时带上它零收益,只是把内部词汇泄给外部厂商。

另:`max_tokens` 不再是常数,改由 `output_budget(profile, request.input_tokens_estimate)`
给出——厂商上限与「窗口剩余」的下确界。见 profiles mirror。

## 2026-07-30 — _parse_args 不再静默 {"_raw": ...}

坏参数 JSON 显式随 tool_use payload 的 parse_error 字段出去((args, err) 双返回),
args 恒为 {}。旧的 _raw 兜底让截断调用带着丢失的字段继续执行,下游报错全部
指向错误方向。解析失败信息带 char 位置与总长,供模型判断截断点。

# modeling/model_client — litellm chunk→ModelEvent 翻译层

LitellmClient 管连接透传,本类管语义:cache_plan 按方言注入 cache_control、usage 双词汇归一(OpenAI cached_tokens 含在 prompt 内→换算为 exclusive)、tool_use_start 名字先到(E3 时序安全)。重大坑:自定义 base_url 时路由必须**显式写死**——模型 id 自带斜杠(minimax/minimax-m2.5、deepseek-ai/DeepSeek-V3)会被 litellm 误当 provider 前缀。但写死的是 provider 决定的**协议**,不是「有 base_url 就 anthropic」:后者让 openai 协议的卡回 AnthropicException(实测)。且路由前缀**无条件前置、不做 startswith 豁免**——平台 id 本身可以以路由名开头(NetMind 的 anthropic/claude-sonnet-5、openai/gpt-5.4),litellm 恒吃掉第一段,豁免会把裸名发上游,NetMind 无裸名 alias 直接 404 unknown model(2026-07-30 dev 事故);双前缀外层被 litellm 消费,完整平台 id 才能上线。tool 方言重写同理,只在 anthropic 路由上做(绕开严格网关对 type:"custom" 的 serde 拒绝),openai 端原样透传。

## 2026-09-11 — provider 文本全入口源头 scrub surrogate

`stream_step` 的三个 provider 文本入口都在此处变成严格可 UTF-8 编码，subprocess 与进程内 executor 两种运行形态由同一处保证，
不依赖出口层兜底：
- `text_delta`（`delta.content`）与 `thinking_delta`（`delta.reasoning_content`）各一个 `SurrogateJoiner`（来自 [[arg_stream.py]]）：
  provider 按 UTF-16 码元切 chunk 时，结尾的高位先挂起、与下一 chunk 开头的低位合成；流结束仍未配对的一半以 U+FFFD 补发一条 delta。
- `arg_delta` 每个 call 一个 joiner，只作用于流式展示；`raw_arguments` 保留原始线上文本用于解析。
- `_parse_args` 解析成功后 `scrub_json_strings`：`json.loads` 保留的孤立 `\uD8XX` 转义或跨 chunk 的原始半边，
  在最终参数里合成或换 U+FFFD，ledger、事件存储、MCP 调用体都拿到干净值。
