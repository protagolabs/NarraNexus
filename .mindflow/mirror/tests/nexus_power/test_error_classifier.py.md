---
code_file: tests/nexus_power/test_error_classifier.py
last_verified: 2026-12-02
stub: false
---

## 2026-12-02 — MRO 匹配与 StepRetry 等待

一个表里没点名、只继承了 `ServiceUnavailableError` 的子类（无状态码、无标记词）必须按父类行重试——只有 MRO 匹配能让它变绿。
`delay_for` / `should_retry` 纯函数测试（`rng`/`now`/`sleep` 注入）：equal jitter 的取值与上下界、巨大 attempt 不溢出；
`retry-after-ms` 先于 `Retry-After`；秒数与 HTTP-date 优先于退避，链下层 SDK 异常 `response.headers` 上的也认；正好 60s 照等，
限流的超长提示不重试且不睡、5xx 的超长提示回到退避、5xx 的短提示照等；畸形/空/非正/nan/inf/已过期回到退避；30s 等待中途取消在三拍（0.3s）内返回，不取消则睡满。

## 2026-09-24 浏览器视觉输入

钉住各家「不支持图片」措辞归为 IMAGE_INPUT_REJECTED（不可重试、legacy 映射 invalid_request），
以及含 image 字样的无关 400 不被误判。

# tests/error_classifier — 分类表与链遍历

overflow 优先、类名>消息、未知保守、遗留映射不漏新词汇、重试策略。
