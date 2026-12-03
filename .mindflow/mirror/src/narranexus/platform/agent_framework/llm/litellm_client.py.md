---
code_file: src/narranexus/platform/agent_framework/llm/litellm_client.py
last_verified: 2026-12-03
stub: false
---
# llm/litellm_client — 全仓唯一 litellm import 点

只管连接与透传(一次流式调用、原始 chunk、超时);不做语义/分类/选模。懒加载(内存纪律:不触模型的进程不付 litellm 足迹);drop_params 防方言参数硬失败;num_retries=0(重试是 loop 的策略)。其他文件 import litellm=架构违规(可 grep)。

价格表有两个出口，都返回原始 dict、语义归调用方（[[model_pricing]]）：`model_cost_map()` 是 litellm import 时拉取的 remote 表；
`bundled_model_cost_map()` 读 litellm 包内自带的价格文件，不联网、每次调用都重新解析（调用方自己缓存），用来给 remote 表已删掉的退役 id 定价。
它调用的 `GetModelCostMap.load_local_model_cost_map` 是 litellm 内部 API，返回包内原文（别名未展开，含 `sample_spec` / `fallback_generalizations`
这类非模型键）；升级可能改掉它，所以座位不做判断、原样透传，由调用方判断，失败时退化为「没有 bundled 价」。
