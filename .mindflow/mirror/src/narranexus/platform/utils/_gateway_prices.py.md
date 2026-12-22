---
code_file: src/narranexus/platform/utils/_gateway_prices.py
last_verified: 2026-12-22
stub: false
---

# _gateway_prices.py — 免费网关价目的生成快照

**生成文件，不手改**：由 `scripts/dev/sync_gateway_prices.py` 从 deploy 仓
`stacks/narranexus-app/litellm/pricing/models.json` 生成；文件头写明来源、价目刷新日期和「GENERATED」。
`tests/utils/test_gateway_price_snapshot.py` 用 `tests/utils/fixtures/gateway_models.json` 重新渲染并逐字节比对，
手改或用别的价目表重新生成而没同步 fixture，都会变红。

**用途**：[[model_pricing]] 只在 litellm remote 表对某个 id 的所有写法都给不出价时才查它，所以它只补缺、不改任何已有价格。
收录网关全部模型（不只是 litellm 不认识的那些），是为了让「remote 表以后删掉某个 id」时也有兜底。

**取值**：每 1M token 的美元价，元组 (input, output, cache_read)。`models.json` 没有 cache-write 价，这里也没有；
`defaults` 行是网关计费兜底，不收录。

**陈旧**：这是一份拷贝。网关刷新价目后它会落后，直到下一次 app 侧重新生成；滞后的价格仍比 $0 接近真实。
deploy 侧的漂移检查不在这里做。

不 import litellm（静态测试守着）。

## 2026-12-22 — Gateway catalogue update

Regenerated from deploy PR #99. The 106 entries include GPT-6.3 Astra and 15 other additions that passed both protocol probes. Existing rates are unchanged. Multi-tier models use the gateway's first price tier, so this fallback is an estimate for longer contexts. The probe ledger still controls per-protocol availability.
