---
code_file: src/narranexus/platform/agent_framework/adapters/openai_agents.py
last_verified: 2026-12-07
stub: false
---

## 2026-12-07（#469 follow-up）— 自己重抛的脱敏异常用实例标记识别，不再按消息前缀

原来 `_sdk_safe_detail` 靠消息前缀认出 `_try_agents_sdk` 重抛的脱敏异常（`_OWN_REDACTED_PREFIXES`：`validation failed at ` /
`(message omitted)`）。这是内容特征不是来源：SDK 将来若有一条消息恰好以这两串开头、后面拼回复，也会原样放行——白名单里
唯一 fail-open 的判断：链上没有校验错误时，任何以这两串**开头**的 SDK 消息既会在描述时原样保留，也会被 `_try_agents_sdk`
原样 re-raise（连同它的整条链）。现在 `_try_agents_sdk` 在抛出的 `ModelBehaviorError` 实例上设属性 `_nx_redacted = True`（常量
`_REDACTED_MARK`），`_sdk_safe_detail` 只认 `_SDK_MESSAGES_KEPT` 前缀**或**这个标记；`_OWN_REDACTED_PREFIXES` 删除。
不用子类：日志写类型名（`sdk_safe_error` 的 `类型: 细节`、`[TIMED]` 的 traceback），子类会改掉这些日志行。原样 re-raise 的条件也改成显式的"链上没有校验错误且消息在
`_SDK_MESSAGES_KEPT` 里"（原来是"脱敏结果等于原消息"，等价于上面那条前缀规则）。
测试：形如我们写法的未标记 SDK 消息（`validation failed at n: <回复>`、`(message omitted) <回复>`）被写成 `(message omitted)`
（`test_other_sdk_messages_are_omitted`）；`_try_agents_sdk` 真正抛出的校验渲染异常再被 `sdk_safe_error` 描述时消息不变
（`test_own_redacted_errors_keep_their_message_when_described_again`）；白名单里的每条消息，只要校验错误挂在链上（直接
cause、cause 的 cause、只在 `__context__` 上三种），抛出的都是新的脱敏异常、链上干净
（`test_allow_listed_sdk_error_with_a_validation_error_on_its_chain_is_not_reraised`，守的是 re-raise 条件里"链上没有校验错误"那一半）。

## 2026-12-07 — Agents SDK tracing 在代码里关掉：`_disable_agents_sdk_tracing` + `_untraced_run_config`

openai-agents 默认给每次 `Runner.run` 建 trace；进程环境里只要有非空 `OPENAI_API_KEY`，后台 exporter 就把
span（system prompt、user input、模型输出、实际服务这次调用的 provider 的 base_url）POST 到 OpenAI 的
trace ingest 端点——不管这次调用实际走的是哪家 provider（NetMind、DeepSeek、用户 BYOK……），provider 调用失败
时也照传（带 error span）。`settings.py` 会把平台的 `OPENAI_API_KEY` 写进 `os.environ`，于是只要部署配了这个
key，helper 的 `llm_function(output_type=...)` SDK 首轮就会把用户内容同时发给 OpenAI。没有 key 时 SDK 只打一行
`OPENAI_API_KEY is not set, skipping trace export`、什么也不发。

修法：`_try_agents_sdk` 在 **每次** `Runner.run` 之前先调 `_disable_agents_sdk_tracing()`——有副作用，改 SDK
全局状态：`set_trace_processors([])`（把全局 processor 列表清空，默认的 OpenAI exporter 一起摘掉）+
`set_tracing_disabled(True)`（全局 manual 开关，SDK 里 manual 开关优先于环境变量
`OPENAI_AGENTS_DISABLE_TRACING`）；再把纯工厂 `_untraced_run_config()` 返回的
`RunConfig(tracing_disabled=True, trace_include_sensitive_data=False)` 传给 `Runner.run`，让这次 run 本身也不建
trace。两步拆成两个函数、调用点写成两行，是为了让"这里在改全局状态"在调用点就看得见（把 config 提成模块级常量
不会丢掉全局那一步）。与下一节的脱敏一起看：`_disable_agents_sdk_tracing()` 在 `try` 之前调用（它不抛
`ModelBehaviorError`），`run_config=_untraced_run_config()` 在 `try` 里面传给 `Runner.run`；`except ModelBehaviorError`
的脱敏 / 原样重抛逻辑不变。

- **为什么每次都做而不是只做一次**：别的东西（第三方库、测试 teardown、插件）若在两次调用之间重新打开
  tracing 或注册了 processor，从下一次 helper run 开始（直到再有人重新打开为止）不会再创建 trace / span，
  也不会再有东西送进那个 processor。**但清空列表不会关掉被摘掉的 processor**：在那之前已经进了它队列的
  span，仍由它自己的后台线程导出。不对被摘掉的 processor 调 `shutdown()`，因为 shutdown 会强制 flush，
  把队列里的东西立刻上传。
- **为什么不在模块导入期做**：本文件所有 `from agents import` 都是调用期导入（整个包导入约 0.8s）；
  `agents` 只有在 `Runner.run` 时才产生 trace，而本文件是 app 里唯一 import `agents` 的模块、
  `_try_agents_sdk` 是唯一调用 `Runner.run` 的地方，所以在这里控制就够了。
  `tests/agent_framework/test_helper_sdk_tracing_disabled.py` 用 AST 扫所有 git 跟踪的 `*.py`（`git ls-files`，
  去掉路径里含 `tests` 目录的；即 `src/`、`backend/`、`packages/`、`plugins/`、`scripts/`、`templates/`、`examples/`、
  `distributions/`、根 `conftest.py` 等；git 忽略的本地目录不算；不在 git checkout 里时跳过，与
  `tests/backend/test_plugins_extra_lockstep.py` 相同；按 `utf-8-sig` 读，带 BOM 的文件也能解析）钉住"只有本文件
  import `agents`"，新增第二个 importer（`git add` 之后）即红；静态 import 和字符串字面量的 `importlib.import_module("agents…")` /
  `__import__("agents…")` 都算，解析不了的文件带文件名直接 fail。`scripts/spikes/smoke_gpt54_models.py` 走的是
  本适配器、不直接 import `agents`，所以同样受这里的开关保护。它看不到：运行期拼出来的模块名、运行期才安装的
  第三方插件。这类模块若在第一次 helper 调用之前跑 SDK，导出的是它自己那次 run 的内容（不是 helper 的）；
  下一次 helper run 之后它不会再产生新的 trace / span 送进自己注册的 processor，但那之前已入队的仍会被导出。
- **不依赖环境变量**：运维另设 `OPENAI_AGENTS_DISABLE_TRACING=1` 结果相同（manual 开关只会关、不会开）；
  设成 `false` 也开不回来。
- `trace_include_sensitive_data=False` 本身**不是**修法（关了它 SDK 仍会上传 provider URL 和元数据），只是
  per-run 的额外一层。

测试（`test_helper_sdk_tracing_disabled.py`）：假 `OPENAI_API_KEY`、删掉 `OPENAI_AGENTS_DISABLE_TRACING`、
重建 SDK 的全局 provider 与默认 exporter、拦住所有真实 HTTP transport 和非 loopback socket，把默认 exporter
的 HTTP client 换成内存记录器；另外在 span 被上传之前必经的两处记账：provider 的 processor 分发（任何真实
trace / span 的开始与结束）和 batch processor 的入队（任何实例，包括已被摘掉的）。断言前直接排空默认 batch
processor 自己的队列（`force_flush()`）——provider 层的 `flush_traces()` 在 tracing 关闭时直接返回，什么都不排空。
跑真实 `llm_function`（成功、provider 400 两种），断言零分发、零入队、零导出、零外连、全局 trace 为 no-op；
processor 已摘掉（手动把开关打开再建 trace：有真实 span，但零入队、零导出）；两次调用间重新打开会被撤销；
`Runner.run` 收到的 RunConfig 关 trace；对照组绕过两步开关时，确实有分发、有入队，记录器收到含 prompt /
输入 / 输出的上传。`test_helper_sdk_fenced_reply.py` / `test_json_extraction.py` 里原先调
`provider.set_disabled(True)`、teardown 再恢复旧值的 fixture（会掩盖这个问题，恢复旧值还可能把 tracing 重新打开），
已由 #469（f95c72de6）删除，改为 `tests/conftest.py` 全局设 `OPENAI_AGENTS_DISABLE_TRACING=1`。本文件的测试不依赖
这个环境变量：fixture 里删掉它并重建 SDK 的 provider / exporter / processor，结束时由 monkeypatch 原样恢复。

## 2026-12-07 — 通用的失败描述搬到 [[helper_reply]]；白名单加防漂移测试

`log_safe_error` / `reply_len` 以及位置 / 错误码渲染搬到 [[helper_reply]]（规则只留一份）；本文件只留 SDK 专属的部分：
`_SDK_MESSAGES_KEPT`（四条 SDK 消息前缀；我们自己的脱敏写法当时另放 `_OWN_REDACTED_PREFIXES`，follow-up 已改成实例标记，见上），
`_sdk_safe_detail` / `sdk_safe_error` 在通用描述之上加白名单。`tests/agent_framework/test_agents_sdk_compat.py` 断言这四条
前缀仍是已安装 SDK 里（构造 `ModelBehaviorError` 的源文件中）某个字符串字面量的开头（f-string 只看第一个占位符之前的
文字）——代码用 `startswith` 匹配，所以只出现在中间不算；SDK 升级改了措辞就红，而不是悄悄掉出白名单、让 blocklist
再也不触发。同文件里剩下的 `input_chars=` / 流式收尾的 `chars=` 改成 `input_len_N` / `reply_len_N`（`glued`）；
这两行只进日志。阶梯校验失败仍用通用的 `log_safe_error`（那里只有 `ValidationError`）。

两条审计行（`strict_schema_rewrite_rejected`、`response_format_level_unsupported`）仍存 `str(e)[:500]`：前者的 `e` 来自本地
schema 改写，没有用户内容；后者是 provider 的 400 错误体，部分网关可能回显请求（含用户输入）——这是"请求侧回显"，
与本节处理的"回复侧"不同，需要按 provider 逐个确认错误体形状，本次不改，记为已知残留。

## 2026-12-06 — helper 失败日志 / 审计 / 异常不带模型回复

（本节按当前代码描述；2026-12-07 起通用规则在 [[helper_reply]]，本文件只加 SDK 专属的白名单，见上一节。）

模型回复里是用户内容，原来有三处把它写进日志：

- Agents SDK 首轮失败：`llm_function` 的 INFO 打 `{e}`，而 SDK 的 `ModelBehaviorError` 消息是
  "Invalid JSON when parsing <整段回复> …"；更隐蔽的是外层 `timed("llm.helper.api_agents_sdk")` 用
  `logger.exception` 记这个异常**连同 traceback**（含链上的 pydantic 错误）。每次首轮校验失败都把整段回复落盘。
- 阶梯取不到 JSON：WARNING 和抛出的 `ValueError` 都带回复前 200 字。
- 阶梯校验失败：WARNING 打 `{e!r} head=<前 200 字>`，然后原样 re-raise pydantic 的 `ValidationError`
  （其文本带 `input_value=`），调用方再记一遍。

怎么描述一个失败（写进日志、审计行、抛出的消息时）：

- 异常链上（自身、`__cause__`、`__context__`，任意深度）有 pydantic `ValidationError`——含 SDK 的
  "Invalid JSON when parsing …"——就用 [[helper_reply]] 的 `validation_detail` 写成 `validation failed at <位置>: <错误码>; …`
  （前 5 条，超出写 `(and more)`）。位置里整数下标保留，标识符形状（≤40 字符）的字段名保留，其它键——开放 dict 下模型自己
  起的键——写成 `<key>`；`extra_forbidden` 错误的最后一段一律写 `<key>`（那就是模型加的键，哪怕形如标识符）；以下标开头的
  位置加 `<root>.` 前缀。错误码写成驼峰（`extra_forbidden` → `extraForbidden`、`invalid_key` → `invalidKey`、
  `int_parsing` → `intParsing`）：分类器把 "forbidden"、"invalid key" 当成独立单词匹配，原样写会让 `extra_forbidden` 被读成
  认证类错误、`invalid_key` 被读成凭据错误；前面粘一个字母就不再是那个单词，每个码仍是一个可 grep 的词。测试对 pydantic 的
  全部错误码逐一断言渲染结果不被 `is_credential_error` / `is_auth_like_error` / `mentions_http_status` / 熔断器读成认证、
  凭据或状态码。
- 链上没有校验错误的 SDK `ModelBehaviorError`：**白名单、失败即关闭**（`_sdk_safe_detail`）。逐一核对 openai-agents 0.19.1 里每个
  `raise ModelBehaviorError(`，`_SDK_MESSAGES_KEPT` 只收四种只含 SDK 文字或 provider 错误体的消息前缀：`ChatCompletion response
  has no choices (possible provider error payload): <provider 错误>`、`Responses stream ended …`（终止事件的 status / error）、
  `Model did not produce a final response!`、`Model returned no final output …`。`_try_agents_sdk` 自己重抛的脱敏异常带实例标记
  `_nx_redacted`，被再次描述时原样通过（按标记认，不按消息长相认）。其余一律
  写成 `(message omitted)`——已知会把模型回复或工具参数拼在后面的（`Expected a dict, got … for JSON: …`、
  `Could not find key … in JSON: …`、`Invalid JSON input for tool …`、`Failed to serialize structured tool input …`），以及任何
  不认识的、SDK 新版本新增或改名的消息（例如 `Invalid JSON input for codex tool: …` 就不在旧的前缀表里）。provider 错误体是
  provider 返回的，不是模型回复（无法从这里证明 provider 永远不回显 prompt，如实记下）。`llm_function` 的 blocklist 判断
  （`_is_response_format_unsupported_error`）读异常消息；`ModelBehaviorError` 里能带上 provider 说 response_format 不支持的
  文字的，是两条带 provider 错误体的消息："no choices"（Chat Completions 路径，本模块用的就是它）和
  `Responses stream ended … error=<provider>`（只在 Responses API 路径出现，本模块走不到）；两条都在白名单里，所以这个判断
  不受影响（blocklist 测试证明）。API 自身抛出的错误不是 `ModelBehaviorError`，原样不变。
- 其它异常（网络、HTTP、provider）仍是 `Type: message`。只用 `sys.modules` 判断 SDK 异常类型，不为此导入 `agents`。
- **不出现裸数字**：这些字符串会进入抛出的异常，失败分类器（`is_credential_error` / `mentions_http_status` /
  熔断器的 `classify_agent_error`）会读它们；"401 validation errors"、"chars=401" 会被读成 HTTP 状态码，给 owner 发
  "检查你的 API key"之类的误报（#464/#467 关掉的那一类）。所以错误数不写，回复长度只进日志，并写成
  `reply_len_401`（下划线粘连，状态匹配器不认）。

落点：

- `_try_agents_sdk` 捕获 `ModelBehaviorError`：只有消息在 `_SDK_MESSAGES_KEPT` 里**且**链上任何位置都没有校验错误时才原样
  re-raise（re-raise 会带着整条链，而链上的 pydantic 错误会渲染出回复）。"链上没有校验错误"这一半由
  `test_allow_listed_sdk_error_with_a_validation_error_on_its_chain_is_not_reraised` 守（白名单消息 × 直接 cause / cause 的 cause /
  只在 `__context__`）；`test_sdk_error_equal_to_our_rendering_is_not_reraised_with_its_chain`（SDK 消息等于我们的渲染，直接 cause 与
  cause 的 cause）现在只证明这种消息出来的是脱敏异常、链上干净——它不在白名单里，删掉"链上没有校验错误"那一半它也照样绿。其余情况在 except 块里只算出脱敏后的消息，**等 except 块结束后**再抛同类型、脱敏消息、带
  `_nx_redacted` 标记的 `ModelBehaviorError`——这样原异常既不是 `__cause__` 也不是 `__context__`（`from None` 只会把它藏起来，`__context__` 上仍然
  挂着带回复的原异常），`[TIMED]` 的 traceback 里也就没有回复。日志 / 审计里不再出现 `ValueError: ModelBehaviorError: …`
  这种双重类型。
- `llm_function` 的两条 INFO（blocklist 命中、瞬时失败）与 blocklist 审计行用 `sdk_safe_error(e)`（`类型: _sdk_safe_detail`）。
- 阶梯：取不到 JSON 时日志记原因常量和 `reply_len_N`，抛出的消息只有原因常量、level、model；校验失败日志记
  [[helper_reply]] 的 `log_safe_error` + `reply_len_N`，并改抛 `ValueError("Schema validation failed …: <摘要>")`
  （`ValidationError` 本是 `ValueError` 子类，没有调用方专门捕获 `ValidationError`）。两种 `ValueError` 同样在 except
  块结束后才抛，链上没有 pydantic 错误。[[anthropic_helper]] / [[cli_helper]] 的最终异常本来就在循环之后、except 块之外
  抛出；skills 只记日志不抛。测试对 SDK 路径、阶梯、两个 Claude helper 断言 `__cause__` 与 `__context__` 都是 None、
  整条链上都找不到回复里的标记。
- 给模型的内容不变：[[anthropic_helper]] / [[cli_helper]] 的修复轮仍把完整校验文本交还给模型（CLI 的修复 prompt
  逐字节不变，测试锁定）。

**不变的行为**（测试证明）：测试覆盖的每种场景里模型调用次数不变——首轮严格校验失败 = SDK 一次 + 阶梯一次；provider 用
"no choices"错误体说 response_format 不支持时照旧 blocklist，下一次调用只走阶梯（1 次）；阶梯 / 修复轮的重试次数不变。

**变了的一个 blocklist 判断（变好了）**：改动前 SDK 的校验错误消息里带着整段回复，如果回复**本身的文字**里有
"response_format"（如 `{"n": "the user asked about response_format"}`），首轮校验失败就会让
`_is_response_format_unsupported_error` 为真，把这个模型的 SDK 结构化输出 blocklist（`_structured_output_blocklist` 是模块级集合，进程剩余的生命周期里一直有效）。现在消息已脱敏，不再出现
这种误判：照旧 2 次调用、不 blocklist（测试锁定）。除此之外变的只有日志、审计行和抛出异常的文字，以及阶梯校验失败时
抛出的类型（`ValidationError` 换成它的父类 `ValueError`）。

**已知残留**：

- 开放 dict（任何 Mapping 字段——`dict`、`defaultdict`、`OrderedDict`、`MutableMapping` 等——或 `extra="allow"`）里形如标识符
  的键会原样出现在位置里——它是模型起的。当前 16 个 helper 输出类型（源码里每个 `output_type=` 实参和
  `parse_helper_reply(…, <类型>)` 的第二个实参，含 skills 的 `_Requirements`）都没有开放 dict。这由测试守住：从源码找出这些
  实参、按所在模块解析（`mod.Model` 这种点号写法也解析；转发的函数参数跳过；解析不出或不是 pydantic 模型就直接失败，不会
  悄悄跳过），再递归检查 pydantic 模型、RootModel、dataclass、TypedDict 和泛型 / 联合类型的参数。以后加开放 dict 字段时
  测试会红，要先决定那些键怎么写。
- 同理，模型如果在开放 dict 里用了一个名叫 `response_format` 的键并且值校验失败，脱敏后的消息里会出现这个词，
  `_is_response_format_unsupported_error` 仍会因此 blocklist——与改动前一样；当前的输出模型都没有开放 dict，所以触发
  不到。

测试：`tests/agent_framework/test_helper_failure_logs_no_model_text.py`（回复里放标记，断言任何日志行——包括
`[TIMED]` 的 traceback——审计行和抛出的消息里都没有它，抛出的异常链上也没有；位置 / 错误码在；回复长度和错误数为 401/403/429/502/503/504
时抛出的消息不被 `is_credential_error` / `mentions_http_status` / 熔断器分类为认证或瞬时错误；blocklist 与调用次数）。

## 2026-12-06 — 宽松 JSON 抽取移出本文件，阶梯改用 [[helper_reply]] 的 `parse_helper_reply`

原来的 `_extract_json_from_llm_output` / `_first_balanced_json`（删掉所有 ``` → 贪婪首 `{` 到末 `}` → 失败再取第一个平衡
对象）有截断回复被校验成更小结果、示例胜出、字符串内容被改、二次方耗时等缺陷，已删除。共享的宽松解析策略现在在
provider 中立的 `agent_framework/llm/helper_reply.py`（三家 helper 都用，不该挂在 OpenAI 适配器下），意图、规则和取舍见
[[helper_reply]]。本文件只剩阶梯第 6 步调 `parse_helper_reply(raw_content, output_type)`：校验失败（答案不合法）照旧抛
`ValidationError`，没有可用候选时抛 `ValueError("Could not extract JSON (<原因常量>; …)")`（`NO_JSON_REASON` 或 `NO_FIELDS_REASON`，
日志同样带上，两种原因可区分）——截断回复不再返回更小 / 全默认的结果。
Agents SDK 首轮（`_strip_outer_code_fence`）不变，仍然严格。

## 2026-12-03 — Agents SDK 首轮容忍外层代码围栏（`_fence_tolerant_output_schema_cls`）

dev 日志 2026-11-26..12-03：helper Agents SDK 首轮校验失败 9 次，9 次的阶梯重试全部解析成功；其中 5 次是
完整对象后面多一个 ``` 围栏（pydantic `json_invalid: trailing characters`）。SDK 对回复原文直接校验、
不认围栏，于是每次白付一整次阶梯调用。

`_try_agents_sdk` 现在给 Agent 传 `_fence_tolerant_output_schema_cls()(output_type)`——`AgentOutputSchema`
子类，请求（strict `json_schema` response_format）不变，只改回复校验：

- 先照旧调 SDK 自己的 `validate_json`。
- 失败后由 `_strip_outer_code_fence` 去掉**至多一行**开头围栏和/或结尾的一个 ```，连同外围空白。开头围栏行：
  回复最前面可以有空白（含换行），然后是 ``` 或 ```json（json 大小写不敏感，前后可有空格 / 制表符），以 LF 或
  CRLF 结束——开头围栏必须独占一行，与 JSON 同一行的开头围栏不处理（该回复照旧首轮失败、走重试）；结尾围栏
  可以与 JSON 最后一行同行。剩余部分必须整段 `json.loads` 成功（一个完整 JSON 文档，前后无多余内容；嵌套深
  到 `json.loads` 抛 `RecursionError` 也算不成功），否则不做第二次校验。文档内部一字不动（字符串值里的 ``` 原样保留）。
- 剩余部分是完整文档时才交给 SDK 的 `validate_json` 第二次校验（同一个 type adapter、同样 strict）。若这次
  也失败（SDK 以同样内容再设一次 span error），抛出的是**第一次的原异常**，类型、消息、cause 与没有这个钩子
  时相同，`llm_function` 的处理与以前一样（INFO 后落阶梯重试一次）。
- 第二次校验成功时，SDK 在第一次失败时设到当前 span 上的 error（`agents/util/_json.py` 的 "Invalid JSON
  provided"）没有公开接口可以清除。2026-12-07 起每次 helper run 都不 trace（见本文件顶部 2026-12-07 条目），当前 span
  是 no-op span，这个 error 不落到任何地方，也不会被导出。
- **每次**救回都打一条 INFO：`[StructuredOutput] fence_stripped output_type=<name>
  fences=<leading|trailing|both>`，不含模型原文，刻意不做按进程去重：生产容器是长活进程，这条日志是回答
  "围栏率变了没""某个 provider 是否开始每次都加围栏（即 strict `json_schema` 实际没生效）"的唯一信号。

刻意**不**恢复的形状（仍首轮失败、走原有的一次重试）：截断的回复（评审实测：30 实体回复被截断时，
"取第一个平衡对象"会把它校验成 0 实体的空结果）、示例对象 + 答案、两个拼接对象、prose / `<think>` 包裹、
`[对象]`、JSON 字符串包着的 JSON、围栏后面还有 prose。这与阶梯路径（现为 [[helper_reply]] 的 `parse_helper_reply`）
是刻意不同的两套策略，不是重复实现（当时阶梯那套会删掉所有围栏再找 JSON 片段，搬到 SDK 首轮会让截断误救重新出现；
2026-12-06 起阶梯那套也不再误救截断，但仍会从 prose / 示例 / 重复副本里挑答案，首轮保持只认围栏外壳）。只用 SDK 公开接口（`validate_json` / `name()`），不读 `_is_wrapped` / `_strict_json_schema` / `_type_adapter`。类在首次调用时构建（`functools.cache`），
`agents` 仍不在模块导入期加载。阶梯路径、两个 Claude helper 客户端及其日志、异常、修复提示均未改动。

测试：`tests/agent_framework/test_helper_sdk_fenced_reply.py`。接受 / 拒绝的形状、strict、截断回复、每次救回的
日志（N 次救回 = N 条，且第二次校验失败不算救回）经 `llm_function`
驱动真实 Agents SDK runner + 假 chat-completions 客户端，按调用次数判定（1 = 首轮接受，2 = 首轮失败后重试）；
"失败抛原异常"和"非完整文档不做第二次校验"直接对 schema 钩子断言。

## 2026-10-29 — `build_helper_openai_client`：helper AsyncOpenAI 的唯一构建点

`llm_function` / `llm_stream` 以前各自拼 `AsyncOpenAI(api_key, base_url)`，skill 的需求抽取路由还有第三份。
现在三处都调本函数。`config.user_endpoint` 时（用户卡，见 [[resolver]]）传
`http_client=egress_sdk_http_client(DefaultAsyncHttpxClient)`：云端钉死出网 + 不跟重定向，
SDK 自带的超时默认值保留（连接上限不保留：传入 transport 后 httpx 直接用它的连接池，即 PublicOnlyTransport 的 100/20；本来就是每次调用新建 client）；本地或平台卡返回 None，走 SDK 默认。拨号被拒时
SDK 把 `UnsafeUrlError` 包成 `APIConnectionError("Connection error.")`，与其它连接失败同路径，不泄地址。

## 2026-09-09 — `json_schema` 档发送 OpenAI strict 兼容 schema（`build_strict_json_schema`）

dev 日志 2026-08-25：helper 槽位切到 gpt-5.4-mini 后一天 104 次 400——`json_schema`
档带 `strict: true` 却发的是裸 `model_json_schema()`：对象没有
`additionalProperties: false`、带默认值的字段不在 `required` 里，OpenAI 的 strict 校验两条都拒。
阶梯随即把 `json_schema` 记成不支持、全部落到 `json_object`，阶梯最想用的那一档在 strict
provider 上永远到不了。

修法是**一个接缝**而不是逐个模型加 `extra="forbid"`：`build_strict_json_schema(output_type)`
= `agents.strict_schema.ensure_strict_json_schema(model_json_schema())`（openai-agents 的公开函数，
与 openai SDK 给 `beta.chat.completions.parse` 用的改写同源：关闭每个对象、全字段 required、
内联带兄弟键的 `$ref`、去掉 None 默认值；不用 openai 的私有模块，锁文件刷新不会变成启动
ImportError）。**只有 `json_schema` 档发它**；system prompt 里的 schema 提示、`json_object` /
纯 prompt 档仍是裸 Pydantic schema——带默认值的字段在那里依旧可省，弱模型不会被逼着编一个值，
客户端解析对多余键也保持宽容（首轮 review I4：统一口径会悄悄改所有 provider 的提示语义；
测试 `test_prompt_hint_keeps_the_raw_pydantic_schema` 与 `test_parse_stays_lenient_to_extra_keys_on_lower_rungs`
钉住两端）。

覆盖面：`tests/agent_framework/test_helper_strict_schema.py` 扫 `src/` 与 `plugins/*/src/`
里所有 `output_type=<Model>` 调用点（当前 16 个模型），逐个断言 strict 合规；再用假 client
断言实际发出的 `response_format` 是 `strict: true` + 改写后的 schema。

**改写会抛、不是 400（2026-09-10 二轮 review C1）**：`ensure_strict_json_schema` 对已带
`additionalProperties` 的对象节点（`dict[str, ...]` 字段、`extra="allow"`）直接
`raise agents.exceptions.UserError`——本地构造期异常，不是 provider 拒绝，`_is_response_format_unsupported_error`
认不出它。初版把 `build_strict_json_schema` 写在阶梯 list 的构建处（任何 try 之外），这类模型会在
发出第一个请求前就把整次 helper 调用炸掉，`json_object` / 纯 prompt 两档根本走不到。仓内 16 个模型
今天都干净，爆炸面是第三方 / marketplace / agent 自写插件经 `llm_function(output_type=...)` 传进来的
模型。现在阶梯的每一档是**延迟构造**（`(level, build_extra)`），`build_extra()` 在循环内自己的
try 里调：抛了就把该 `output_type` 记进 `_strict_rewrite_unsupported`（**按类型的限定名 + schema 指纹缓存**，键是
`module.qualname#<sha256(sorted model_json_schema)[:16]>` 字符串而非类对象，免得把插件按次造的类钉在内存里；
带指纹是复审 PR#392 M4：同模块两次 `create_model("Foo")` 形状不同时不再共用判决，形状相同仍合为一个键，
`test_a_same_named_model_with_a_different_shape_keeps_the_strict_rung` 钉住；且只有
`json_schema` 档的失败才入缓存，将来别的档位自带构造逻辑时不会顺手把 strict 档关掉；不是按
`(base_url, model)`——失败是 schema 自身的性质，若记到模型能力集上，其余 16 个合规模型在同一模型上
会一起被降到 `json_object`，正是 08-25 修复要够到的那档）、`logger.warning` + 审计事件
`strict_schema_rewrite_rejected`（走既有 `_audit_framework_downgrade` 通道，不静默），然后 `continue`
到 `json_object`。`_do_call` 那个 try 保持只处理网络/provider 错误，没有放宽。测试
`test_rejected_strict_schema_degrades_to_json_object`（只发一次请求、落 `json_object`、审计一次、二次调用
不重建）与 `test_rejected_output_type_does_not_demote_the_model_for_others`（同模型上 `ContinuityOutput`
仍走 `json_schema`）钉住；把 try 去掉即红。

`from agents.strict_schema import ensure_strict_json_schema` 挪进 `build_strict_json_schema` 函数体
（二轮 review M2）：模块级 import 把整个 `agents` 包（~190 模块、实测 0.8s）拉进每个加载本适配器的进程
（backend / MCP module server / worker），而本文件其余 `from agents import ...` 本来就都是调用期导入。

## 2026-09-07（批 1 三轮复审移植）— 空 slot 的旧行为如实记录

旧代码 `is_default = (model == "default")` 对空串为假，两条分支都 `return openai_config.model`，即把**空模型 id**
发给上游（400）。现在空串与 `"default"` 哨兵同义——这是模型解析合一时唯一一处有意的可观察行为变化，docstring
已写明；`tests/nx_kernel/contracts/test_resolve_model.py` 钉住新行为。

## 2026-09-03（批 1）— 模型解析合一

`_resolve_model` 改为调用契约层 `resolve_helper_model(honour_requested=True)`；旧 docstring 的「三种模式」中模式 2/3 返回值相同，「官方端点 vs 自定义端点」判断从未影响结果，`_OFFICIAL_OPENAI_BASE_URLS` 已连同它删除（零其他引用）。唯一行为差异：slot 为空串时以前直接回落 `OpenAIConfig.model`，现在与 `"default"` 哨兵一致先取调用点偏好——这是三份实现合一后的统一语义，`tests/nx_kernel/contracts/test_resolve_model.py` 钉住官方/自定义端点同输出与空 slot 行为。

## 2026-08-25 — helper 调用子相位计时（诊断埋点，无行为变化）

`llm_function` 里把一次 helper 调用拆成子相位计时，回答「一次 helper LLM 慢在哪」：
是模型/网络（`llm.helper.api_agents_sdk` 或 `llm.helper.api_fallback`），还是 SDK 包装
开销——每次新建 `AsyncOpenAI` 客户端的 `llm.helper.client_build`、记账写库的
`llm.helper.record_cost`。外加入口一条 `[HelperTiming] llm_function start` INFO 打出
`model / input_chars / output_type`。**纯 `timed()` 包裹既有 `await` + 一条 log，零控制
流改动**。缘起：叙事门 continuity/unified-match 两个 helper 在生产被感知「十几秒」，而裸打
litellm 只有 2-3s，怀疑差距在 SDK 包装层（连接不复用/记账）——此埋点用来坐实。

## 2026-08-03 — 接上 [[_prompt_probe]]（默认关闭的诊断挂点）

`_run_agent` 在 `self._resolve_model(model)` 之后调一次 `_probe_emit("openai",
model_name, instructions, user_input)`。**无行为变化** —— 探针默认关闭，且门在做任何
哈希/栈回溯之前就判掉。

**为什么挂在这里而不是别处**：这是本 SDK 唯一一个同时握有「最终 model_name」和
「instructions / user_input 各自的原文」的点。二者必须同时在手才有意义 —— 探针要回答的
问题是那约 6 次 helper 调用有没有 ≥4096 token 的相同前导，而
`instance_decision` 把 85 字符常量当 instructions、18K 全塞 user_input 这个事实，
只有看到这个切分才暴露得出来（`instructions` 映射到 `system`，所以「给 system 加
cache_control」实际会去缓存那 85 个字符）。三个 helper SDK 各在自己的同类位置挂一次。

import 是**模块级**的，与 [[cli_helper]] / [[anthropic_helper]] 一致。初版写成函数内
import，实测 `llm._prompt_probe` 与本模块之间无循环依赖，纯属不一致，已统一。

## 2026-07-21 — 新增对外共享的 `json_repair_note()`(Lark bug #2)

在 JSON 抽取工具旁(`_extract_json_from_llm_output` / `_first_balanced_json`)新增
`json_repair_note(reason)`,生成一条"你上一轮不是合法 JSON,请只输出纯 JSON 对象"的
re-prompt。这是**对外契约**:两个 Claude helper SDK([[anthropic_helper]] /
[[cli_helper]])在结构化输出抠取/校验失败时,用它做有界修复重试。放在本文件是
因为本文件已 owns 抠取逻辑,helper 侧只需复用。提示保持泛化(无场景专有词,铁律 #4)。

## 2026-07-09 — 平衡扫描精确化(PR review Minor)

抽出 `_balanced_end(text, start)`:用**类型化配对栈**(`{`↔`}`、`[`↔`]`)而非共享
depth 计数,`{"a": 1]` 这类错配会被判为不平衡(而非"平衡但随后 loads 失败")。
`_first_balanced_json` 改为**遍历每个 opener**:某个候选虽平衡但 `json.loads` 失败时,
继续找下一个 opener(不再一失败就 return None),对象内含数组等嵌套仍整段捕获。

## 2026-07-08 — `_extract_json_from_llm_output`: 首个平衡对象兜底

抽取器原本只做贪婪匹配(首个 `{` → 末个 `}`),单个**嵌套**对象要靠贪婪才能整段
捕获。但 codex CLI helper 的流会把消息**重复两遍**(流式增量 + item.completed 全量
副本,措辞有时略有出入),于是文本里是 `{...}{...}` 两个拼接对象,贪婪跨到最后一个
`}` → 整段 `json.loads` 失败 → 原来直接返回 None,结构化 helper 调用全挂。

新增 `_first_balanced_json`(带字符串/转义感知的括号配平扫描)作为**兜底**:仅在贪婪
路径解析失败后才跑,返回**第一个**平衡的 `{...}`/`[...]`。纯增量、零回归(既有能解析
的输入行为不变)。回归测试见 `tests/agent_framework/test_json_extraction.py`。

> 注:文本重复的**根因**在 codex_official translator 对 `agentMessageDelta`(增量)
> 与 `item.completed`(全量)双重 emit 成 `response.text.delta`——这条也影响 agent
> 主链路的 `ResponseProcessor.append_text`,风险面大,单独立项处理(author-local todo)。这里只在
> helper 抽取侧做鲁棒化,保证结构化调用正确。

## 2026-07-03 — de-silence missing usage (Phase 0 / module H)

The three cost sites (`_record_cost` for the Agents-SDK path, the stream path,
the structured-fallback path) now branch: when a live cost context exists but the
provider returned 0/absent usage, call `cost_tracker.warn_missing_usage(...)`
instead of silently skipping. Turns an invisible accounting miss into an
auditable WARNING. The response_format ladder consumes no tokens on a failed
level (provider rejects before generating), so nothing is multi-counted (verified in the token-accounting audit,
2026-07).

## 2026-05-29 — self-downgrade events audited to DB (E2)

`_audit_framework_downgrade(event_type, detail)` writes permanent
downgrade events to the `service_audit` table (service="llm_framework")
so they survive docker restart and are queryable (incident lesson #4/#5).
Fired at: blocklist add (`agents_sdk_blocklisted`) and `_mark_unsupported`
(`response_format_level_unsupported`). Best-effort, never raises.

## 2026-05-29 — A1/A2 (blocklist isolation + slot model)

Blocklist keyed by (base_url, model); only a clear "unsupported
response_format" error blocklists (transient/5xx never do — lesson #3).
`_resolve_model` honors the user's concrete slot model over a call-site
hint (rule #15; hints are OpenAI-catalog names that 404 on third-party
endpoints).

## 2026-05-28 — `_fallback_chat_completion` 升级成 3 层 response_format 阶梯

Production bug：NarraNexusPM agent 02:39 那次 `narrative.continuity_detect`
在 DeepSeek-V4-Flash 上返回 `structured=fallback_first_fail`，导致继承的
fallback 走纯 prompt-engineering 路径，正则抠 JSON 偶尔抠出错误内容。

修改：fallback 路径不再"光靠 prompt + 正则"，而是**3 层 response_format 阶梯**，
按可靠性从严到松依次尝试：

| 层级 | 含义 | 谁支持 |
|---|---|---|
| `json_schema` (strict) | API 层强制返回符合 Pydantic schema 的 JSON | OpenAI / V3.1 / V3 / Together / Anyscale |
| `json_object` | API 层强制返回任意有效 JSON object | 上面那些 + **V4-Flash / V4-Pro** |
| (无 response_format) | 当前的纯 prompt-engineering 路径 | 兜底 |

每个 `(base_url, model)` 的能力缓存进 `_response_format_capability: dict[tuple, set[str]]`。
某一层在某模型上抛 "response_format type unavailable" 之类 → 那一层从该模型的
集合里 drop，后续调用不再试。Transient 错误（rate limit / 5xx / network）
**不** downgrade 层级，原样 re-raise。

NetMind 实测（`tests/agent_framework/_manual/probe_response_format.py`）：
- V3.1 三层全支持，停在 `json_schema`，1 API hop
- V4-Flash / V4-Pro `json_schema` → 400 "unavailable"，自动 fall to `json_object` 成功，
  cache 学到后续只 1 hop
- V3 三层全支持但响应包 ```json``` fences，`_extract_json_from_llm_output` 已经能剥

测试覆盖：
- `tests/agent_framework/test_structured_fallback_ladder.py` — 11 个单元测试，
  mock OpenAI client 覆盖每一层降级路径 + cache + 错误分类
- `tests/agent_framework/_manual/smoke_*.py` — 真打 NetMind 的 smoke
  test（需要 `NETMIND_API_KEY` env，不进 CI 默认 run）

## 2026-05-27 — `_last_llm_call_info` ContextVar 添加 `response_format` 字段

3 层阶梯落到哪层会被 `_fallback_chat_completion` 记到 ContextVar 上
（`{"structured": ..., "response_format": "json_schema" | "json_object" | "prompt_only"}`），
调用方 / `timed()` tag 能读出来。

# adapters/openai_agents.py — Helper LLM 适配层（结构化输出 + 兼容 think-block 模型）

## 为什么存在

Narrative 选择、Module 决策、数据提取等辅助 LLM 调用需要结构化输出（Pydantic model），而系统支持多种 OpenAI-compatible 端点（官方 OpenAI、NetMind、Yunwu、本地模型）。问题是不同模型对 `response_format` 的支持差异很大：minimax、deepseek 等会返回 `<think>...</think>` 推理块，无法直接解析为 JSON。这个文件提供统一的 `llm_function()` 接口，优先走 OpenAI Agents SDK 结构化输出路径，失败后自动降级到手动 JSON 解析路径，并通过 blocklist 机制避免对已知不支持结构化输出的模型重试。

## 上下游关系

被 `narrative/` 包（Narrative 选择决策）、`module/_module_impl/`（Instance 决策）等需要 helper LLM 的地方调用。调用者传入 `instructions`、`user_input`、`output_type` (Pydantic class)，拿回 result 对象后读 `result.final_output`。

配置读自 `api_config.openai_config`（ContextVar proxy），确保多租户并发安全。`model_catalog.get_max_output_tokens()` 提供每个模型的 token 上限。

和 `adapters/claude/sdk.py` 的区别：这个文件处理有限上下文的"工具性调用"（决策、提取、分析），Claude SDK 处理无限 turn 的完整 agent loop。两者不互相调用。

## 设计决策

**运行时 blocklist**：`_structured_output_blocklist` 是进程级 set，第一次遇到结构化输出失败的模型就加入，后续所有调用直接跳 SDK 走 fallback。这样不需要配置文件，自动适应新模型。缺点是 blocklist 不持久化，进程重启后会重新尝试一次 SDK 路径。

**`_resolve_model()` 的三种模式**：`"default"` sentinel 值允许调用方指定 per-call 的模型名（官方 OpenAI 多 model 场景）；指定具体 model 且官方端点时强制用该 model；非官方端点时总用 slot 配置的 model（代理端点往往只支持特定模型名）。

**`max_completion_tokens` vs `max_tokens` fallback**：先试 `max_completion_tokens`（新 API），如果 provider 报错再 fallback 到 `max_tokens`（旧 API）。这是为了兼容不同 provider 的 API 版本差异。

**阶梯的 JSON 解析**：交给 [[helper_reply]] 的 `parse_helper_reply()`（候选 = 完整顶层 JSON 值；截断 / 坏文档没有候选；从后往前第一个提到模型字段的候选决定结果）。

## Gotcha / 边界情况

- blocklist 是进程级全局变量，一个用户触发的模型失败会让所有用户的该模型都走 fallback 路径。这在单模型多用户场景下是期望行为，但如果不同 provider 用同一个 model name 则可能误 block。
- `_SimpleResult` 和 `_ParsedResult` 是私有包装类，调用方不应该直接 isinstance 检查它们。

## 新人易踩的坑

- `result.final_output` 在没有 `output_type` 时是字符串；有 `output_type` 时是 Pydantic model 实例。两种情况的类型完全不同，调用方需要根据是否传了 `output_type` 来决定如何处理返回值。
- 测试时如果用假的 `openai_config.base_url`（非官方端点），`_resolve_model` 会强制用 slot 配置的 model name，即使你传了其他 model 名也不生效。


## 2026-08-18 — owner 工具改名跟随

`send_message_to_user_directly` 拆成 `reply_owner`（回答刚说话的 owner）与 `notify_owner`
（未被问就主动告知）。两者行为相同但纪律相反，合成一个工具就要求模型每轮自己判断该用哪种
register。本文件里改到的是该 handler 注册的 `user_reply_tool_names` / 相关文案 —— 一两行，
但 registry 条目是**活的行为**：它决定哪些工具调用算作这个来源的一次回复，也是
`render_origin_declaration` 取 label 的同一条记录。规范解释见
[[chat_module.py]] 与 [[message_source_handler.py]] 的 2026-08-18 条目。
