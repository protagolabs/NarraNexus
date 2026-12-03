---
code_file: scripts/dev/sync_gateway_prices.py
last_verified: 2026-12-03
stub: false
---

## 2026-12-03 — 从网关 `models.json` 生成 `_gateway_prices.py`

与 `gen_theme_tokens.py` 同型：`--write` 生成，不带则只校验是否过期（过期退出 1）。不同点：输入在 deploy 仓，
所以路径是必填参数、CI 不跑它；过期由 `tests/utils/test_gateway_price_snapshot.py` 对着仓内 fixture 抓。

- **确定性**：按 id 排序、浮点用 `repr`；`--source-date` 是价目表刷新日期（参数，不取今天）；
  `SOURCE_MODELS_SHA256` 是 `models` 列表内容的哈希，与条目顺序、键顺序无关。
- **严格**：币种不是 USD、id 重复（含仅大小写不同，查价时会折叠大小写）、缺必填价、负数或非数字、出现不认识的字段，一律报错。
  不认识的字段报错而不是丢掉：deploy 侧以后加了 cache-write 列，生成器必须先学会它。
- 忽略 `defaults`（计费兜底，不是价格）和 `_comment` / `_source` 等说明字段。
- 重新生成后，把同一份 `models.json`（只留 `currency` / `defaults` / `models`）拷到 fixture。
