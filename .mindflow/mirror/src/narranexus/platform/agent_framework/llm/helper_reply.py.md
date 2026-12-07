---
code_file: src/narranexus/platform/agent_framework/llm/helper_reply.py
last_verified: 2026-12-07
stub: false
---

# llm/helper_reply.py — helper 结构化输出的宽松解析（唯一一份策略）

## 为什么存在

provider 不强制 JSON 的 helper 结构化调用——OpenAI 兼容阶梯重试（[[openai_agents]] 的 `_fallback_chat_completion`）、
[[anthropic_helper]]、[[cli_helper]]、skills 插件的需求提取（[[routes]]）——都要从模型回复里取出答案再交给
pydantic 校验。原来各自"抽取 + `validate_json`"，抽取器 `_extract_json_from_llm_output` 放在 OpenAI 适配器里，有四个
实测缺陷：截断回复被当成更小的成功结果（30 实体回复被截断后校验成 0 实体，静默丢数据）、前面的示例对象胜出、所有
``` 和 `<think>` 被全局删（字符串值也被改）、逐个 opener 重扫的二次方耗时（20k 个 `{` 约 15s，阻塞事件循环）。现在
所有调用方都只调本文件的 `parse_helper_reply(text, output_type)`。放在 `llm/` 而不是某个厂商适配器里，是因为三个
厂商的 helper 都依赖它（铁律 #9）。

## 策略（四句）

1. 候选是回复里完整的顶层 JSON 值（文本一字不改）。
2. 回复结尾还有未闭合的值，或者某个值在文档中途被打断（嵌套容器之后遇到 `)` 或类型不配的闭括号），说明回复里的答案
   是坏的——此时**没有任何候选**，抛 `NO_JSON_REASON`，调用方走原有修复 / 重试 / 报错。
3. 从最后一个候选往前，第一个**提到输出模型字段**（含别名）的候选就是答案：合法则返回，不合法就抛它自己的
   `ValidationError`（修复轮正好把这个错误给模型看）。
4. 没有候选提到字段时，只接受"整个回复里唯一带括号的文本就是一个空对象 `{}`"（空答案）；其余一律抛
   `NO_FIELDS_REASON`。括号是在**原始文本**上数的，think 块、markdown 链接、`[no entities found]` 这类带括号的 prose 都算——
   这是有意的：任何一个括号都可能是一个读不出来的答案所在的位置。

## 设计决策

- **扫描**：一次线性扫描。值之外 `<think>…</think>` 整块跳过，未闭合的 `<think>` 遮住其后全部文本。opener 只在 JSON
  可能开始处才开值（`{` 后是 `"` 或 `}`，`[` 后是 JSON 值或 `]`）；`:{ ok`、`{ as required`、LaTeX、`{'a': 1}`、
  `[the docs` 都是 prose。opener 后只剩空白直到结尾 → 算未闭合（token 上限截在答案开头的可能性远大于 prose 以孤括号
  结尾）。值之内跟踪字符串 / 转义。`)`（字符串外的 JSON 里不会有）或类型不配的闭括号结束这个值：里面还没开过嵌套
  容器 → 是 `the range [0, 1)` 这种平的 prose，从该字符后继续；开过 → 是中途坏掉的文档，整个回复没有候选（若从坏点
  之后继续，`{"entities": [...], "x": f(1), "y": {"entities": []}}` 里坏点之后的 `{"entities": []}` 会顶替答案）。值之外
  不跟踪引号。保留最后 32 个**能解析**的值。
- **为什么从后往前**：模型把 prose、示例、草稿副本放在答案前面（codex 流式副本在前、completed 全量副本在后），修复
  提示也要求以对象结尾。
- **为什么跳过不提字段的候选**：这条路径上多数输出模型靠默认值接受 `{}` / `{"note": "done"}` / 任意对象，答案后面的
  这类对象会把答案换成全默认值。
- **为什么第一个提字段的候选即使不合法也由它决定**：越过它会让前面的示例或后面靠默认值合法的对象顶替一个坏答案
  （`{"entities": "oops"}\n{}` → 静默空列表）。
- **为什么规则 4 这么窄（结构性兜底）**：三轮预审的同一根因是"真答案因为某种原因对扫描不可见，然后一个不带字段的尾随
  对象被兜底接受"。答案不可见的所有途径——被前面未闭合 / 被否决的片段吞掉、写成 `{'persona': 'P'}` 被 opener 规则跳过、
  不能解析（单引号值、尾逗号）、在 think 块里、超出 32 个候选的窗口——都会在那个不带字段的候选之外留下括号；只用字段外
  的键作答（`{"people": [...]}`、实体列表写成 `[{"name": "A"}]`）则是答错了 schema。规则 4 只接受"唯一带括号的文本就是
  `{}`"，因此这些情况都不会再静默成全默认值，而是失败、走修复。
- **只解析一次**：每个候选只在 `_extract_json_candidate_pairs` 里 `json.loads` 一次（带 `RecursionError` 防护），返回
  `(原文, 值)`；`parse_helper_reply` 直接用解析好的值，公开的 `extract_json_candidates` 仍返回 `list[str]`。以前同一段文本
  在选择阶段又被解析两次且没有防护——在 Python 栈深度影响 json 递归上限的版本上（3.12 之前），边界深度的候选可能
  在第一次通过、第二次抛出 `RecursionError`，越过四个调用方的 `except ValidationError / ValueError`。CPython 3.13 的
  json 解码器用固定的 C 递归预算（本机约 9997 层），同一深度两次解析结果相同，所以那个窗口在这里测不出来；只解析一次
  从结构上排除了它，测试钉住"边界附近的深度只会是解析不了 / 校验不过，绝不抛 RecursionError"（经 `parse_helper_reply`
  和 Anthropic helper 的修复轮）。
- **唯一静默取错类别的可观测性**：多于一个候选提到字段时（答案后面又有带 schema 字段的对象就属于这种），记一条
  WARNING `[HelperReply] multiple_field_candidates output_type=<模型> count_<n>`，不含回复内容；计数写成 `count_<n>`
  （下划线粘连，HTTP 状态码匹配器读不出来；而且受 32 个候选的窗口限制，最大就是 32）。只观测，不改变选择——
  `Example: {...}\nAnswer: {...}` 照旧取答案。日志放在共享函数里而不是让调用方各记一条：四个调用方（阶梯、两个
  Claude helper、skills）都自动得到同一条、同一个标记的日志，不需要再改一个返回值或加模块级计数器；函数仍然只返回
  或抛出，日志是它唯一的副作用。
- 对 pydantic 模型，完整的单元素 `[{...}]` 在提到字段时当作其中的对象（交给校验的是原文切片，不是重新 dump 的 JSON）；非模型输出类型（生产调用方没有）把每个候选都当作
  提到字段，即最后一个候选决定（`dict[str, int]` 下 `{"a": 1}\n{}` 得 `{}`）。
- 线性：一遍字符扫描，对不重叠片段 `json.loads`，至多 32 次校验；没有递归，`RecursionError` 当作不能解析。约 1MB 的
  对抗输入也远在几秒之内解析完（纯 Python 逐字符），helper 回复受 max_tokens 约束远小于此。测试不用绝对墙钟阈值，
  而是比较 n 与 2n 长度（各取三次最小值）的耗时比 < 3，外加 5 秒上限，与机器快慢无关；对照测试证明同一检查能抓住
  一个刻意做成二次方的扫描，dev 的抽取器在 2000 / 4000 个 `{` 上的比值是 4.0。

## 对照 dev 抽取器

测试表 + 四轮预审的全部探针（共 194 行，按事先写定的"正确结果"判定）：50 行变好、117 行不变（其中 1 行两边都错：已填示例
在前、答案是裸 `{}`，`{}` 不提字段，示例胜出）、**27 行变差**，全部钉在测试里：

- （4 行，静默取错）答案**后面**出现一个提到 schema 字段的对象，不论空的还是填了值的，它胜出：`... would be {"persona": ""}`、
  `{"entities": []}`、`An example with no data would be: {"persona": "x"}`、答案 `)` 之后的 `{"entities": []}`。dev 碰巧取到答案
  （它取第一个）。"非默认值优先"会让答案**之前**的已填示例压过随后诚实的空答案，是捏造数据，所以不做。
- （7 行）看起来像 JSON 开头、之后不闭合的 prose：`"{" as asked`、`Use {"key" in templates`、`see ["the docs`、`see [1] and [2`、
  `Is {"a" your key?`、`Also possible: ["a", "b"...`、答案前单独一行的 `[`。
- （6 行）答案在一个被 `)` 或错配闭括号否决、且已含嵌套容器的片段里或之后：`See [1, then: {...} (done)`（单独 / 后跟 `{}` /
  后跟 `{"note": ...}`）、`Entities from msgs [3, 4 and 5: {...} (2 more were skipped)`、`Is {"a" your key? {...} (ok)`、
  `{"a": [1} oops` 之后的答案。
- （2 行）回复以孤零零的 `{` 结尾（`Hope this helps :{`、`send {`）。
- （1 行）未闭合的 `<think>` 后面跟着答案（与"推理草稿后面什么都没有"无法区分）。
- （1 行）答案后面又跟了 32 个以上的对象（答案超出窗口；剩下的都不提字段 → 拒绝）。
- （5 行）空答案 `{}` 旁边还有别的括号文本，括号按原始文本数：`{}\n{}`、`{}\nRange [0, 1).`、`{} [no entities found]`、
  think 块里有括号、markdown 链接。
- （1 行）非模型类型 `dict[str, int]` 下 `{"a": 1}\n{}` 得 `{}`。

除 4 行静默取错外，变差的行都是失败 → 修复轮（阶梯路径没有修复轮，直接报错）。

## 上下游

- 两个原因常量 `NO_JSON_REASON` / `NO_FIELDS_REASON` 不含模型原文；阶梯的异常 / 日志和 skills 的 WARNING 都带上它，
  以区分"没有 JSON"和"有 JSON 但没有期望的字段"。
- 调用方：[[openai_agents]]（阶梯）、[[anthropic_helper]]、[[cli_helper]]、skills [[routes]]。
- 测试：`tests/agent_framework/test_json_extraction.py`（形状表、坏文档、规则 4、已知取舍、对抗耗时、经真实 helper 的调用
  次数）、`tests/skill_module/test_requirements_extraction_parsing.py`。
