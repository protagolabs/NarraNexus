---
code_file: plugins/builtin.frameworks.nexus_power/src/narranexus_plugins/frameworks_nexus_power/core/_nexus_power_impl/session/error_classifier.py
last_verified: 2026-12-02
stub: false
---

## 2026-12-02 — 按类层级分类、余额先于限流（共用平台标记）、状态码表、退避加抖动并认 Retry-After、等待可取消

在 origin/dev e3d6f85c0 上用本地假 provider 驱动真 litellm（1.94，两条路由）实测出的缺陷，逐条对应：

- **只认叶子类名**：litellm 的 `MidStreamFallbackError`（流式响应中途断开）是 `ServiceUnavailableError` 子类，旧表按
  `type(e).__name__` 子串匹配，它落进 UNKNOWN 不重试。现在逐个遍历异常链，每个异常按其 **MRO 类名精确**匹配；同一个异常内
  表序即优先级（子类行在父类行前）。外层先于内层：litellm 映射过的外层类最能代表它的判断。
- **余额耗尽的 429 被当限流重试**：litellm 把它映成 RateLimitError，类名行先于消息行命中。现在「钱/预算花完了」的判断排在
  类名表**之前**，而且**不在本文件另列一份**：直接问平台的 `llm/failure.is_out_of_credit_message`——就是平台 `classify_self_serviceable` 判 out-of-credit
  用的那份标记（余额 + 免费档预算两组；用户提示、job 无额度暂停都读它，熔断器则把这类 self-serviceable 失败整个豁免、不计数）。之前本文件有一份 8 条的副本，已经漂移（缺
  `exceededbudget` / `balance not enough` 等，网关的 `ExceededBudget` 429 照样被重试），所以合并成一处。
  已知取舍（与 dev 的平台结果相同）：Gemini 的每分钟限流（免费档和付费档）也以 OpenAI 的余额耗尽原句「You exceeded your current
  quota…」开头，两层都把它判成余额耗尽、不重试；要把两者分开会改变 job 暂停和熔断的结果，留待 Owner 决定。
  泛化的 `quota` 仍留在最后的消息表里，「Resource has been exhausted (e.g. check quota)」这类限流照样重试。
- **Anthropic 路由的 402/403/422 被当 SERVER_ERROR 重试**：litellm 对没有专门类的状态码抛 `APIConnectionError`，
  `status_code` 还是合成的 500；真实状态码留在链里的 `AnthropicError.status_code` 和 httpx `response.status_code`。新增一张
  状态码表（取链上**最内层**的状态码），排在类名表之后、传输类名（APIConnectionError / httpx TransportError / 内建
  ConnectionError）之前——有真实 HTTP 状态就不算「连接断了」。402 在实测里还会被 httpx 消息里的「Payment Required」先命中，
  表里的 402 行是兜底。
- **退避无抖动、无视 Retry-After**：无提示时是 equal jitter（`min(base·2^(n-1), max)` 的一半到全部之间均匀取），不会退化到接近 0。
  异常带 `retry-after-ms`（OpenAI / Anthropic SDK 都优先读它）或 `Retry-After`（秒数、HTTP-date）时以它为准；litellm 1.94 把
  provider 响应头挂在它抛出的异常的 `litellm_response_headers` 上，链下层 SDK 异常在 `response.headers`。提示**超过**
  `max_retry_after_s`（60s）时：**限流（RATE_LIMIT）不重试**，step 当场以限流失败——限流器已经说了更早发会被拒（评审实测：
  retry-after 120 → 睡 60 → 照样失败），等到上限再发只是白花一个请求；**其它可重试错误（5xx 等）忽略这个超长提示**、照常抖动
  退避——CDN / 网关给 5xx 挂的 Retry-After 往往只是默认值，dev 上本来就是退避重试。哪些类型的超长提示有约束力是一张小表
  （`_BINDING_HINT_TYPES`）。这不是新的上限，尝试预算不变。畸形、非正、已过期的值忽略，回到抖动退避。
  **每 step 3 次尝试的预算没动**（预算长度待 Owner 定）。
- **等待期间 Stop 不生效**：等待按 0.1s 一拍轮询本 turn 的取消信号（assembly 把 `cancel` 交给默认 `StepRetry`），取消即提前
  返回；loop 在重试循环顶部检查取消、以 INTERRUPTED 收工，不再发出下一个请求。
- 最内层状态码会沿 `__context__` 走（litellm 重抛不带 `from`），所以链上无关的被处理异常理论上可能给一个没被分类的外层
  错误借来旧状态码——低风险，docstring 里写明。

都还是数据表，没有按 provider 分支、没有模型名。新分类全部落在既有词汇里，平台侧消费方（legacy error_type、熔断、job 暂停、
self-serviceable）拿到的值都在 `CLI_ERROR_TYPES` 之内。

## 2026-09-24 浏览器视觉输入

新增 `_IMAGE_REJECTION_MESSAGE_MARKERS`，在类名表之前匹配（包装同样是普通 BadRequestError）。每个标记都
显式点名 image/vision/multimodal（OpenAI「image_url is only supported」、DeepSeek「unknown variant
`image_url`」、vLLM「is not a multimodal model」等），普通 400 不会被误判。retryable=False：它是确定性
错误，唯一的重试是 loop 的一次性撤图修复。

## 2026-07-31（当天二改）— PREFILL_REJECTED 是 retryable

原先标 retryable=False,理由是「循环会先改写请求,原样重试没意义」。**实测推翻了这个
假设**:dev 网关上,活跑里真正撞到这个 400 的那个对话形状(以 tool result 结尾,根本
不是 assistant 结尾)重放三次全部 200。上游负载均衡,只有部分后端拒绝——这个 400 说的
是「哪个后端接的」,不是「我们发了什么」。

所以它性质上属于**不稳定传输类**,和 SERVER_ERROR 同类,交给 StepRetry 退避重试。
loop 里那个一次性的续写修复仍然保留,负责「对话真的停在 assistant 中间」的那种真情形。
标 False 的代价实测过:初号机 2026-07-31 那轮已经把文件写成功了,却被一次抽签杀掉整个
turn。

## 2026-07-31 — overflow 串表补 Anthropic 的「输入+输出」墙

`input length and \`max_tokens\` exceed context limit: 154321 + 128000 > 200000`
和串表里既有的说法**一个词都不重合**,原先直落 BadRequestError 行 → 不可重试的
INVALID_REQUEST → turn 当场死。补 "context limit" / "exceed context" 后至少退化成
压缩重试。真正该让我们不撞这堵墙的是 profiles 的 output_budget 钳制,这两行是它下面
的网。

## 2026-07-31 — prefill 拒绝串表插在类名表之前

网关某些后端拒绝「以 assistant 结尾」的对话(400 "does not support assistant
message prefill")。包装它的是普通 litellm BadRequestError,若走类名表会被判成
死路一条的 INVALID_REQUEST——所以 prefill 串表和 overflow 串表一样**先于**类名
表命中。顺序即语义,调换=功能回退(测试 test_classification_table 里那行
BadRequestError(PREFILL_400) 就是钉这个顺序的)。

# session/error_classifier — 规则表分类器

消息标记表、类名表、状态码表、传输类名表,遍历异常链,阶段顺序即语义(见 DefaultErrorClassifier docstring);overflow 串表(业界收集)优先命中。litellm 异常按 MRO 类名匹配——本文件永不 import litellm(懒加载纪律)。StepRetry 是单 step 重试上限,不是轮次上限(铁律 #14 辨析写死在 docstring)。
