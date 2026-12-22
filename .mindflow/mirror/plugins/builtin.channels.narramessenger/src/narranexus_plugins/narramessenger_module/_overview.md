---
code_file: plugins/builtin.channels.narramessenger/src/narranexus_plugins/narramessenger_module/
stub: false
last_verified: 2026-12-22
---

## Why it exists

NarraMessenger（前身 NexusMatrix）是 NetMind 基于 Matrix 的 IM 平台。这个包把它接成一个 IM 渠道，
和 lark / slack / telegram 一样坐在通用的 `channel_*_base` 抽象上，以 `builtin.channels.narramessenger`
插件的形式发布（清单见包外的 `narranexus-plugin.json`）。

## Design decisions

- **传输是 Matrix 原生（Direct Matrix）。** trigger 用 matrix-nio 对 homeserver 做持续的 `/sync`
  long-poll 收消息，回复和主动外发都是 `room_send`。早期版本走过 Narra 的 Gateway 轮询 + `/chat/send`
  （纯 HTTP、没有 Matrix client），2026-07 起整体换成 Matrix，我们这边的 Gateway trigger 已删除。
  NarraMessenger 侧的 `POST /api/agent-gateway/connect` 仍是它支持的 fallback，只是我们的绑定流程不再走它。
- **每条要回复的消息先过 Narra 的 `authorize-event`**，失败即拒（fail-closed）。群里不 @ 的消息只进记忆、不回复。
- **文本路由和语音模式是两条独立的判定**，都用「有效成员数」，即排除每个托管房间里都有的 appservice 机器人：
  - 文本按 DM 还是群聊处理，先看 Narra 写的 `ai.netmind.room_creation.v1` 状态；没有这个状态时，有效成员数为 2 算 DM。
  - 语音模式另外要求有效成员数恰好为 2。房间声明为 DM 但人数不符或未知时，照常回复，只是按纯文本处理。
- **附件走 Matrix 媒体**：入站经鉴权下载后落到 workspace，出站用 `narra_send_media`。
- **绑定用 claim**：`narra_bind` 向 Narra 领取一次凭据（secret token + Matrix 身份），不从 setup guide 里抓。
- **绑定期的两个目标分开设闸（仅云端）**，都用 `assert_public_http_url_in_cloud` 预检，见 `_narramessenger_service.py.md`：
  - bind link 由用户粘贴，它的 base URL 在首个 HTTP 请求前预检；绑定会话再用 `egress_connector()`
    在建立连接时校验当次解析出的地址。绑定的 HTTP 请求从不跟随重定向（本地模式也一样）。
  - homeserver URL 来自 claim 响应，在 `runtime-ready` 完成远端绑定、写入凭据之前预检。
    绑定会话不连接它；之后由 Matrix trigger 使用，所以这里的预检不等于运行时连接也被固定。
- **narra-cli 由平台提供**：模型只通过 `narra_cli` MCP 工具调用，API 命令的 token 和 endpoint 按绑定注入
  （顶层 `help` 及 `help <主题>` 跳过，它们不接受任何 flag；`<domain> --help` 照常注入），模型自己不安装、不配置。
- **`narra_cli` 透传先过命令安全层**：首个 token 必须在 `ALLOWED_DOMAINS` 白名单里，`configure` / `doctor` / `im send` 拒绝，
  agent 自带的 `--token` / `--token-file` / `--endpoint` 一律拒绝（否则会覆盖注入，把 bearer 发到任意 host）。
  真正的注入防线是 `shlex.split` + `shell=False`。见 `_narra_command_security.py.md`。
- **语音通话**是一个独立子系统，在 `voice/` 子包里（Narra RTC 语音契约，当前做到 v15 的回复绑定和控制面）。

## Files

只列入口；私有实现（`_*.py`）的设计理由见各自的 mirror，不在这里重复——这份清单因此不会每加一个文件就过期。

- `matrix_trigger.py` — 渠道 trigger（`ChannelTriggerBase`）：`/sync` 循环、分类与鉴权、流式回复。
  运行时由 `descriptor.py` 的 `trigger_ref` 发现，**路径是部署契约的一部分**。
- `narramessenger_module.py` — 渠道 module（`ChannelModuleBase`）：对模型的说明、`send_to_agent`、回复提取。
- `narramessenger_context_builder.py` — 每轮的 prompt 组装和 turn envelope。
- `descriptor.py` — 渠道描述符：凭据 schema、回复工具登记、trigger / service 的引用。
- `contribution.py` — 清单里点名的贡献表（modules / triggers）。
- `routes.py` — 只有来电预热的两条机器对机器路由（`POST /api/narramessenger/prewarm`、
  `GET /api/narramessenger/prewarm/status`），由 NarraMessenger 后端在语音呼叫振铃时调用。
  绑定、凭据查看和解绑走通用的 `/api/channels/narramessenger/…` 路由，不在这个文件里。
- `plugin_hooks.py` — 只实现 `onWillExportManagedChannels`（Manyfold 凭据导出）。
- `narra_cli_client.py` — 启动 narra-cli 的唯一入口：定位二进制、按上文规则注入凭据、把 CWD 设为 agent workspace
  （解析不到 workspace 时继承父进程目录，下载的文件会落在那里）。
- `api.py` — 这个插件包对其他包公开的 facade。
- `voice/` — 语音通话子系统，见 `voice/__init__.py.md`。
- `resources/` — 随包分发的静态资源（精简版 narra-cli 命令参考）。

MCP server 名是 `narramessenger_module`。平台不按模块分端口：host 在同一个 `MCP_PORT` 上
把每个 server 挂到 `/mcp/<server_name>`（见 `module_runner.py`）。
