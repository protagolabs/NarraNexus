---
code_file: plugins/builtin.frameworks.nexus_power/src/narranexus_plugins/frameworks_nexus_power/core/_nexus_power_impl/session/turn_ledger.py
last_verified: 2026-12-02
stub: false
---

## 2026-12-02 — `close_turn` 不收 `cost_usd`

turn_done 不再带价格（[[loop]] 同日条目）。

## 2026-12-02 — `discard_step` 交回被丢的文本与 CoT；`keep_fragment`

`discard_step` 清空的东西和以前完全一样（文本、CoT、调用、`_open` 里的调用），只是把被丢的 `(text, thinking)` 返回——loop
断流续写时要用（[[loop]]）。另外两个调用方不读返回值：loop 的空 step 丢弃、以及测试。`keep_fragment(text, thinking)` 把它们
（从不带调用）当成一个 step 折叠：成为一条纯文本 assistant 消息，续写那一步按既有的续写折叠规则折进去；它若接在一条纯文本
assistant 后面（续写中又断了），就折进那一条。前置条件写进方法并断言：必须紧接 `discard_step()`、文本非空白——否则一个还开着的
step 的调用会没有结果地折进消息，或空文本让 CoT 留给下一步。合不成一个方法：loop 必须先无条件丢弃，保不保留要等 `should_retry`
返回才知道。另加只读的 `thread_id`（loop 的诊断日志用）。

## 2026-12-02 — discard_step docstring 去掉「v1 NoRetry 默认」

生产 retry 座位早就是 `StepRetry`，重放 step 是常态；docstring 改成按现状描述，行为不变。

## 2026-12-02 — 续写折进被续写的消息；`turn_done` 带续写次数

`_fold_step_message`：上一条本 turn 消息是**不带 tool_calls** 的 assistant 时，这一步接着它写（loop 要求续写被切的文本；
没有别的路径会让两步之间没有 user/tool 消息），于是折进那一条：文本追加、本步的调用挂上，`reasoning_content` 按顺序用空行隔开
拼起来——写出这条消息各段文字的每一步都贡献自己的思考，这和空 step 被放弃的 CoT（丢弃，见 [[loop]]）不是一回事。
不带调用的那条才会被延长——带 tool_calls 的消息后面跟着它的结果，永不延长。新 dict 替换旧 dict 而不是原地改（之前的请求还持有
旧 dict）。这让文件头的不变式 2（角色交替）在续写路径上也是构造保证：OpenAI 路由不合并相邻同角色消息，严格的兼容端点会 400。
本 turn 的投影（`_turn_messages`）里回复是一条消息；跨 turn 的历史由 `history_projection` 从事件日志重建，它本来就把连续的独白段折成
一条 assistant，两边一致。
事件日志（`entries()`）、UI 事件、每步 usage 都按 step 记，不受影响；`discard_step` 只作用于还没折叠的 step，丢弃一次续写尝试
不会动到它要续写的那条。`close_turn(continuations=…, empty_continuations=…)`：本 turn loop 决定续写的次数（上限切断与断流续写都算）、以及续写那一步什么都没加且不是被上限截停的次数，作为诊断写进 `turn_done`，从不用作上限。

## 2026-12-02 — 记录整段 prompt 而非未缓存部分

`done` 事件把 `usage.context_tokens` 记下，经 `last_context_tokens()` 读出（原名 `last_input_tokens`，名字随语义改掉，不留别名）。原来记 `usage.input_tokens`（只含未命中缓存
的部分），缓存打得越好，ToolResultPruner 的 75% 窗口阈值越晚（或永不）触发，loop 的输出钳制也低估输入。

## 2026-09-24 浏览器视觉输入

带图的工具结果：provider 视图里 tool 消息 content 为 [text, image_url...]，由 projector 再搬到 user 消息。
事件日志（NDJSON 真相文件、子进程 stdout）只记 `ToolImage.describe()`（mime、base64 长度、sha256），
不记字节——没有任何路径会用日志重建 provider 请求，存字节只会让每张截图多写几 MB。

## 2026-09-08 — 步内 CoT 折进 assistant 消息的 `reasoning_content`

`thinking_delta` 此前只发 ui 轨、不进账本状态；折叠出的 assistant 消息没有 CoT。DeepSeek 思考模式要求
同一轮工具循环里产生 tool_calls 的那段 CoT **原样回传**，否则下一次请求 400「reasoning_content must be
passed back」——NetMind OpenAI 端点 + DeepSeek-V4-Pro 实测每个多步工具回合都死在第 2 步（2026-09-08，本地
插件工场 E2E 抓到）。现在按步累积 `_step_thinking`，`_fold_step_message` 有则写 `reasoning_content`（无则不写键），
`discard_step` 一并丢弃。账本只负责**保留**；发不发给 provider 由投影按 `ProviderProfile.thinking_replay` 决定
（见 [[projector]]、[[profiles]]），所以这里对所有 provider 行为一致。

## 2026-07-30 — tool_use_start 发「名字先行」ui 事件

`record_model_event` 的 `tool_use_start` 从「无账本状态、返回空」改为发一条
ui 轨 `TYPE_TOOL_USE_START`（payload = call_id + tool_name）。参数是流式生成
的，名字远早于调用完成就已知道——不发这条事件，前端只能等 tool_use（参数齐）
才知道在调什么，长参数流上是一段可见的空窗。不进账本状态：真相由随后的
tool_use 落定（同 call_id 覆盖语义在 adapter/前端实现）。

# session/turn_ledger — 回合唯一真相

三不变量构造保证(配对只能经 synthesize 收口/角色交替经步末折叠/seq 唯一分配)。step 文本+调用在 step_done 折叠成单条 assistant 消息(role 交替成立的机制)。compaction 登记 seq→消息替换,投影替换、日志留全史。resume=base 前缀续 seq。
