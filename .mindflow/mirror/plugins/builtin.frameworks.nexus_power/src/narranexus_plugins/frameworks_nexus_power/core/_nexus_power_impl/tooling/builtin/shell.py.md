---
code_file: plugins/builtin.frameworks.nexus_power/src/narranexus_plugins/frameworks_nexus_power/core/_nexus_power_impl/tooling/builtin/shell.py
last_verified: 2026-12-02
stub: false
---

# tooling/builtin/shell — bash 执行

自建进程组+超时全组 SIGKILL(孤儿进程事故类)、输出帽、exit code 附注。bash_background/process 是 P3 座位(schema 诚实:未启用不注册)。

## 2026-12-02 — 输出保头保尾、内存有界；超时也带已有输出

超过上限的输出保留开头和结尾各约一半，中间换成「省略了多少字节/共多少字节」的标记。原来只保开头，而构建/测试的
错误或结论恰在结尾。这条不看 exit code：**成功的长输出格式也变了**（原来是前 60k + `[truncated N chars]`），
因为通过的构建同样把总结写在结尾，失败与成功用两套截断没有道理。上限数值没调；MCP 结果的通用上限另行设计，不在这里。

上限约束的是**命令写出、被保留的字节**（60_000，标记算在预算里）。渲染出的文本**无条件**不超过这么多个字符（每个解码出的字符至少消耗一个保留字节，标记是 ASCII 且在预算内）；合法 UTF-8 时也不超过这么多字节。输出不是合法 UTF-8 时（二进制、非 UTF-8 locale 的 CLI），每个解不了的字节最多变成一个 U+FFFD（编码后 3 字节），编码后可达上限的 3 倍——和 dev 按字符截断时一样。所以对非 UTF-8 输出，`_MAX_OUTPUT_BYTES` 不是载荷上限。

60_000 的意图是 token 预算：约 15K token 的 ASCII 输出。数字没变，单位从字符换成了字节：按字节才能在解码前就把收集量封顶，而且字节比字符更接近 token 成本。代价是中日韩文字为主的输出（每字约 3 字节）能保留的字符约为原来的三分之一（实测 2.5 万个汉字：dev 全留 25,000，现在留 19,960）。上限小到装不下标记时构造即报错。exit code 行另附在后，失败时 `as_text` 再在前面加 ERROR 行。只存开头和滚动的结尾，内存不随输出增长（两次读取之间最多上限的两倍），省略数按原始字节精确。字节到渲染时才解码，跨两次读取的字符不会变成 U+FFFD；被头尾切口切断的字符整个丢掉、算进省略数；命令自己输出的 U+FFFD 是内容，不当切口残渣删。标记说的「重定向到文件再分段读」
是真话：bash 本身就能做到。

超时：输出边读边收，取消读取后已读到的仍在，结果带上 kill 之前打印的内容（常常就是卡住的原因），error 不变。
kill 之后再读管道最多 0.5s，只是尽力而为（超时或管道出错都不影响已有输出和超时原因）：整组被杀时管道立刻关闭；若有 setsid 逃出进程组的进程还占着管道，0.5s 后放弃，
那之后它写的不会出现。

## 2026-07-29 — 环境变量是白名单，不是继承

agent 的 shell 拿到的 env 由 `_ENV_ALLOWLIST` + `ctx.extra_env` 拼出来，
**不是** `{**os.environ}`。原来那种写法把宿主进程手里的一切都递给了模型——
provider key、DB 密码、master secret——一条 `env` 全读走（铁律 #20 划的
scoped creds 线，2026-07-29 review 抓到）。

白名单里的项是「让 shell 成为一个能用的 shell」所需，不是「让它有特权」所需：
没有 PATH 什么都解析不了，没有 HOME git 和各种 CLI 行为异常，locale 缺了
非 ASCII 输出会乱。本回合自己的 scoped 值走 `ctx.extra_env`，那是**应该**
在的。将来 agent 真需要哪个变量，一次加一个、明确地加。

