---
code_file: src/narranexus/platform/utils/logging/_setup.py
last_verified: 2026-12-07
stub: false
---

## 2026-12-07 — `setup_stderr_logging()`：不调 `setup_logging` 的进程也不打栈帧局部变量

loguru 在 import 时自己装一个 stderr handler，`diagnose=True`：`logger.exception` 会把 traceback 每一帧的局部变量值打出来
（helper 的模型回复、用户输入、provider key）。`setup_logging` 一直会 `logger.remove()` 掉它，但有几个进程从不调
`setup_logging`（executor、NexusPower 的单回合 runner、model_sync_runner、sqlite proxy、model_sync 的运维 CLI），它们就一直
带着这个 handler。`setup_stderr_logging()` 把它换成同一个 sink、同样默认级别和格式（`logger.add(sys.stderr)` 用的就是
loguru 默认值，`LOGURU_*` 环境变量照样生效），只关 diagnose——不引入 `setup_logging` 的格式、文件 sink 和换行转义，
这些进程的输出形状不变。默认 handler 总是移除，替代的那个按 loguru 自己装默认 handler 的条件才加（`sys.stderr` 可用、
`LOGURU_AUTOINIT` 开着），三种情形都有测试（web search 子进程那份同样规则的副本跑同一组用例）。这个条件读自 loguru 的私有模块
`loguru._defaults`（`pyproject.toml` 约束 `loguru>=0.7.3,<1`，`uv.lock` 锁在 0.7.3）：不改成自己读环境变量（那是把 loguru 的布尔解析抄一份），也不改成
`logger.remove(0)`（id 0 只有在 autoinit 开着时才是默认 handler，否则是进程自己加的第一个 sink）；`autoinit-off` 那条子进程用例
同时是这个私有面的漂移哨兵——loguru 改名或删掉它，import 失败、子进程非零退出、测试红。已经调过 `setup_logging` 的进程里它什么都不做（`_INITIALIZED` 非空），所以不会清掉那边的 sink；
两种调用顺序都有测试。`tests/utils/test_log_sinks_never_diagnose.py` 静态要求每个带 `__main__` 且 import loguru 的模块
调这两个之一，或者内联写 `logger.remove()` 加 `logger.add(..., diagnose=False)`（web search 子进程，它不能 import 本包）；
开发者手动 demo 按名单豁免并写明理由。这个检查只认**启动路径**上的调用：模块顶层语句（含 `__main__` 块）以及它们按名字调用
的本模块函数（递归）；只被当参数交出去的函数（FastAPI 的 lifespan、回调）不算——它跑得更晚。它只查"在路径上"，不查先后：
放在 `asyncio.run(main())` 之后、`main()` 末尾、`except` 分支里或 `if False:` 下面的调用都算通过；跨模块调用和 `self.x()` 不跟。
backend 由 uvicorn 按 `backend.main:app` 导入，`__main__` 块不跑、`setup_logging` 在 lifespan 里，所以它在 import 时先调
`setup_stderr_logging()`：在 `backend/main.py` 自己后续的 `backend.*` / `narranexus.*` 导入（config、auth、路由……）之前；另有一条
测试检查这个顺序。平台包不在此列：import 日志包时 `narranexus/platform/__init__.py` 已经执行，它带进来的平台模块（db_factory、
agent_runtime 等）在这次调用之前就已导入。

## 2026-10-30（auto-review #429）— JSON 模式不做换行转义

JSON 编码本身已转义 message 里的换行，patcher 再转一次会让消费方拿到字面 `\\n`；JSON 模式
改装显式的空 patcher（`configure(patcher=None)` 不会清掉上一次的 patcher）。

## 2026-10-30 — 消息里的换行一律转义；`_TEXT_FORMAT` 成为与部署侧哨兵的契约

`logger.configure(patcher=_escape_line_breaks)`：消息里的 `\n`/`\r` 转成字面 `\\n`/`\\r`。
原因：多处会原样记录用户文本（聊天输入、agent 名），内嵌换行会另起一行、看上去像一条独立
的真实日志。**这是日志卫生，不是防伪边界**：`{exception}` 渲染的异常文本、uvicorn 自带
handler、`print`、子进程输出照样原样进同一个流，不调 `setup_logging` 的进程（executor、
model_sync 等）也不覆盖。需要信任某行日志的地方必须自己验证——越界日志行因此带 HMAC 签名
（见 `_security.py.md`）。异常栈保持多行。代价：本来就想打多行的消息现在显示为一行带 `\n`。

### 契约

部署仓哨兵的 `abuse.boundary_violation` 从行首匹配 `[security.boundary]` 行，依赖这里的
行头格式（见 `_security.py.md`）。改格式要同步部署仓。

## 2026-08-10 — 末位注册网络 ship sink(观测性 push)

`ship_config()` 解析到部署方 env 才注册([[_ship.py]]),注册失败仅
warning——**外发是可选的,日志本身不是**。放在 stderr/file sink 之后
是刻意的:坏掉的收集器配置永远不能连累本地 sink。meta 档通过注册
level=25 在分发层过滤。

# _setup.py — single per-process logging entry point

`setup_logging(service_name)` is called once per process; idempotent per
service_name (cached in `_INITIALIZED`). Adds a stderr sink + a rotating file
sink under `$NEXUS_LOG_DIR` or `~/.narranexus/logs/<svc>/`, registers the AUDIT
level, and installs the stdlib intercept bridge.

## 2026-05-22 — resilient log dir (a bad dir must not crash the service)

Root cause of a fresh-machine "Connection failed": the log dir
(`~/.narranexus/logs/<svc>`) was created with a bare `mkdir()` and **no guard**.
On a user whose dir was unwritable (created by root on an earlier run / locked
or MDM-managed home — observed: `PermissionError [Errno 13] .../.narranexus/logs`)
the exception propagated and **killed sqlite_proxy/backend on startup** → the DB
never came up → the desktop UI could only show "Connection failed".

Fix: `_ensure_writable_log_dir(preferred, svc)` prefers **creating/repairing the
correct dir**, not working around it:
1. Probe an actual file write (`mkdir(exist_ok=True)` succeeds silently on an
   existing-but-unwritable dir, so a touch/unlink probe is required).
2. If not writable but **we own** an ancestor under `$HOME` → `_chmod_repair`
   adds u+rwx and retries. This genuinely fixes a too-tight-perms dir.
3. Only if ownership is **foreign** (root, or another Mac's uid carried over by
   Migration Assistant — which a user process cannot chown) → fall back to a
   temp dir AND print the exact `sudo chown -R <user> ~/.narranexus` fix.
4. If even that fails → `file_logging_ok=False` → `setup_logging` runs
   **stderr-only**. The service always starts.

The `probe_writable` / `chmod_repair_owned` / `chown_hint` primitives now live in
`utils/fs/fs_safety.py` (shared with the SQLite backend so logs + DB behave
identically); `_setup` imports them under its old `_`-prefixed names so existing
monkeypatches keep working. They touch ONLY dirs we own, within `$HOME` (never
`/` or `/Users`). Warnings go to stderr — and the desktop log drainer now mirrors
all sidecar stderr to the app's own stderr, so a terminal launch shows them live.

Gotcha: don't "simplify" back to a bare `mkdir` — that reintroduces the
service-killing crash. The desktop app + `scripts/dev/dev-local.sh` also gained a
readiness gate that surfaces such a startup death with the stderr tail + log
path, but the real fix is here: logging never takes the process down.
