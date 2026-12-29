# dsh-bridge

开源的双端协同插件：**Antigravity（总指挥官 / 审查者）↔ DeepSeek Harness（施工执行者）**。

Antigravity 通过标准 MCP 工具按**项目 → 会话**的层级选择目标，把任务单发给用户**指定**的 DeepSeek Harness 会话（也可以按用户授权创建并绑定会话），DeepSeek Harness 桌面界面实时可视化执行；执行完毕后由原生后台等待任务自动回传并唤醒 Antigravity 审查。审查不通过可自动发返修单，但默认最多自动返修 **2 次**，仍不通过就停下向人类汇报，严防无限循环。

> 仅本机回环通信、仅 Bearer Token 鉴权、不读取任何模型 API 凭据文件。适合个人桌面自动化，**不用于公网暴露或多人共享**。

## 特性

- 📡 纯本地双端：Cordis 插件启动 `127.0.0.1:17890` HTTP API；Antigravity 端是纯 Python 标准库 MCP stdio Server，零第三方依赖。
- 🔐 默认安全：强随机 256-bit Token；常量时间比对；拒绝任何 `Origin` 头；拒绝非本机 `Host`；Python 客户端禁用系统代理并拒绝 HTTP 重定向。
- 🗂️ 先选项目再选会话：聚合已有 DSH 项目（Windows 路径规范化去重），按项目过滤会话；可在指定项目内创建带标题的新会话，也可持久化默认项目/会话绑定。
- ⏳ 不阻塞 MCP：`dsh_send_task` 默认立即返回 `turn_id`；单次 `dsh_wait_session` 最多 120 秒；长时间等待交给 Antigravity 原生后台任务 `server/wait_cli.py`，完成后再唤醒审查。
- 🧵 不撞车：会话运行中再次 `send` 返回 `409 SESSION_BUSY`；在途等待不轮询、不消耗模型额度。
- 👀 实时可见：任务直接注入 DeepSeek Harness 会话，桌面 UI 像用户发送一样显示执行过程。
- ✅ 可靠完成判定：等待基于 DSH 官方 `sessionController` 事件流与游标，不会把上一轮的历史消息误当成本轮回复；超时、等待审批（`input_required`）与真正完成互相区分。
- 🔁 有限返修：内置 `SKILL.md` 协同纪律与自动返修上限（默认 2 次）。
- 🧰 Windows 一键脚本：构建、备份、把插件注册为 DSH 本地 bundle 并安全卸载；只维护自己的登记项，不覆盖其他插件配置。
- 🧪 完整自验：TypeScript 单元测试（51 个）+ Python MCP 单元/端到端回环测试（45 个）+ Windows 安装/卸载脚本测试（87 条断言）；使用本地 Mock Bridge，不需要真实 DSH 会话或真实 Token。

## 架构

```text
┌──────────────────────────────────────┐
│ Antigravity（MCP client）            │
│ 总指挥官 / 审查者                    │
└──────────────────┬───────────────────┘
                   │ stdio：JSON-RPC 2.0（换行分隔）
                   │ initialize / tools/list / tools/call
┌──────────────────▼───────────────────┐
│ antigravity-plugin-dsh-bridge        │
│ plugin.json + mcp_config.json        │
│ skills/dsh-bridge/SKILL.md           │
│ server/mcp_server.py（纯标准库）      │
│ server/wait_cli.py（原生后台等待）    │
└──────────────────┬───────────────────┘
                   │ HTTP 127.0.0.1:17890
                   │ Authorization: Bearer <token>
┌──────────────────▼───────────────────┐
│ dsh-plugin-commander-bridge（Cordis） │
│ index.ts → server.ts                 │
│         → session-adapter.ts         │
│         → config.ts / workspace.ts   │
│ inject: ['sessionController',         │
│          'workspaceRegistry']        │
└──────────────────┬───────────────────┘
                   │ 官方 Cordis Session Runtime API
┌──────────────────▼───────────────────┐
│ DeepSeek Harness 会话 + 桌面 UI       │
└──────────────────────────────────────┘
```

配置发现：DeepSeek Harness 插件首次启动时生成 `~/.dsh/commander-bridge.json`（Windows 下即 `%USERPROFILE%\.dsh\commander-bridge.json`），MCP Server 与 `wait_cli.py` 读取同一文件。Token 与默认绑定只保存在本机配置文件中，Token 不出现在 HTTP 响应、MCP 文本、命令行、日志或仓库里。

## 仓库结构

```text
dsh-bridge/
├── README.md
├── LICENSE                                  # MIT
├── .gitignore
├── packages/
│   ├── dsh-plugin-commander-bridge/         # DeepSeek Harness 原生 Cordis 插件 (TypeScript)
│   │   ├── package.json
│   │   ├── tsconfig.json
│   │   ├── tsconfig.test.json
│   │   ├── cordis.patch.yml
│   │   ├── locale/en.json, locale/zh.json   # DSH 插件列表本地化标题与简介
│   │   ├── assets/icon.svg                  # DSH 插件列表图标
│   │   ├── src/
│   │   │   ├── index.ts                     # Cordis 入口：加载配置、注册 effect、启动回环服务
│   │   │   ├── server.ts                    # 127.0.0.1 HTTP API + Bearer 鉴权 + 并发保护
│   │   │   ├── session-adapter.ts           # 封装官方会话枚举/创建/发送/等待完成
│   │   │   ├── workspace.ts                 # 项目路径规范化、聚合与过滤
│   │   │   ├── config.ts                    # 配置加载、Token 生成、持久化绑定、安全写入
│   │   │   └── version.ts
│   │   └── tests/                           # 鉴权、跨域、409、等待、超时、创建/绑定、项目归一化、元数据等单元测试
│   └── antigravity-plugin-dsh-bridge/       # Antigravity 标准插件
│       ├── plugin.json                      # 官方合法顶层字段
│       ├── mcp_config.json                  # 本地 stdio MCP Server 注册
│       ├── server/mcp_server.py             # 纯 Python 标准库 MCP stdio Server（并发工具调用）
│       ├── server/wait_cli.py               # 后台分段等待 CLI（每段 ≤120 秒，总预算可配）
│       ├── skills/dsh-bridge/SKILL.md       # 协同工作流与返修护栏
│       └── tests/                           # MCP 协议、并发、绑定、项目过滤与 wait_cli 测试
└── scripts/
    ├── install.ps1                          # Windows 一键安装（构建、备份、注册 bundle、迁移旧 patch）
    ├── uninstall.ps1                        # Windows 一键卸载清理
    ├── lib/DshBridgeProfile.ps1             # profile package.json / 旧 patch 的受管更新逻辑
    └── tests/test-install.ps1               # 安装/卸载脚本自动化测试
```

## 环境要求

- DeepSeek Harness 桌面版，具备 Cordis profile（desktop）。本插件的类型定义按 **DSH 0.4.0-rc.2 的 `sessionController` 契约**编写；其他版本请先按“兼容性”一节核对。
- Node.js 22+ 与 npm（仅用于构建 TypeScript 插件）。
- Python 3.10+（MCP Server 只使用标准库）。
- Antigravity（App / CLI / IDE）支持插件目录与 `mcp_config.json`。
- Windows PowerShell 5.1+ 或 PowerShell 7+（一键脚本）。
- 可选：`agy` CLI（本机验证插件清单，例如 `agy plugin validate`）。

## 快速开始（Windows）

### 1. 获取并安装

```powershell
git clone <your-repository-url> dsh-bridge
cd dsh-bridge
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install.ps1
```

默认安装位置：

| 组件 | 位置 |
|---|---|
| DeepSeek Harness 插件包 | `%USERPROFILE%\.dsh\profiles\desktop\node_modules\dsh-plugin-commander-bridge` |
| DeepSeek Harness profile 登记 | `%USERPROFILE%\.dsh\profiles\desktop\package.json` 的 `dependencies` 与 `dsh.profile.bundles`（只维护本插件项） |
| DeepSeek Harness bundle patch | 插件包内 `cordis.patch.yml`（由 DSH bundle 加载器应用，不写入 profile 根 patch） |
| Antigravity 插件 | `%USERPROFILE%\.gemini\config\plugins\dsh-bridge` |
| 配置备份 | `%USERPROFILE%\.dsh\backups\dsh-bridge\<timestamp>` |

可用参数：

```powershell
# 使用自定义 profile / 插件目录
.\scripts\install.ps1 `
  -ProfileDir "$env:USERPROFILE\.dsh\profiles\desktop" `
  -DshHome "$env:USERPROFILE\.dsh" `
  -AntigravityPluginsDir "$env:USERPROFILE\.gemini\config\plugins"

# 跳过 npm 构建（要求 lib 已构建）
.\scripts\install.ps1 -SkipBuild
```

安装脚本的行为：

1. 在 `packages/dsh-plugin-commander-bridge` 中按需执行 `npm install` 并执行 `npm run build`。
2. 校验 profile 的 `package.json` 可解析、目标旧插件目录确实属于 `dsh-plugin-commander-bridge`、Antigravity 目标目录确实属于 `dsh-bridge`；同时拒绝覆盖非本地 spec 或指向其他位置的本地同名依赖（仅允许已指向当前仓库插件包的重复安装），以及 profile 根 `cordis.patch.yml` 中未受管的 `id: dsh-bridge` 行。任何冲突都会在修改文件前中止。
3. 在备份目录保存原 `package.json`、`cordis.patch.yml`（如存在）以及即将被替换的旧插件目录。
4. 用原子替换更新 profile `package.json`：把 `dsh-plugin-commander-bridge` 以本地 `file:` 依赖加入 `dependencies`（同盘优先相对路径，跨盘用绝对路径），并把包名加入 `dsh.profile.bundles`；其他依赖、bundle 与字段原样保留。
5. 若旧版本在 profile 根 `cordis.patch.yml` 留下 `# >>> dsh-bridge managed block >>>` 受管块，只移除该块，其他行原样保留。当前版本由插件包内的 `cordis.patch.yml` 经 DSH bundle 机制加载，不再往 profile 根 patch 新增行，避免重复 `id: dsh-bridge`。
6. 将构建后的 DSH 插件包（含 `lib`、`locale`、`assets`、`cordis.patch.yml`）复制到 profile 的 `node_modules`，将 Antigravity 插件目录复制到插件目录。
7. 写入失败时自动回滚本次修改；不读取、不修改任何凭据文件。

> 若使用官方 **Plugins → Add plugin**（或 `plugin_manager install_bundle`）安装了同名插件，本脚本仅在该依赖已指向当前仓库插件包（可视为重复安装）时才更新登记；非本地 spec 或指向其他位置的本地安装都会在修改文件前中止，不会被覆盖。使用本脚本安装时，不需要也不应该再往 profile 根 `cordis.patch.yml` 手写 `id: dsh-bridge` 行。

### 2. 启用并验证

1. 重启 DeepSeek Harness 或重新加载 desktop profile（使 `dsh-bridge` Cordis 插件启动）。
2. 重新加载 Antigravity / 其 MCP 配置，确认插件 `dsh-bridge` 已启用。
3. 在 Antigravity 中依次调用：
   - `dsh_health` → 应返回 `{ ok: true, version, pid, uptime_sec }`；
   - `dsh_list_workspaces` → 让用户选择项目 `path`；
   - `dsh_list_sessions(workspace="<项目 path>")` → 找到指定会话 `id`（同时核对 `title` / `workspace` / `status`）；
   - `dsh_bind_session(session_id="<会话 id>", workspace="<项目 path>")` 持久化绑定；或在用户明确授权时用 `dsh_create_session(workspace="<项目 path>", title="<标题>", bind=true)` 新建并自动绑定；
   - `dsh_send_task(session_id="<会话 id>", prompt="<完整任务单>", wait=false)` → 立即返回 `turn_id`。

单次 MCP 等待最多 120 秒；不要用 MCP 工具调用硬等一小时。发送后按“原生后台等待”启动 `wait_cli.py`（见下文与 SKILL），由 Antigravity 后台任务在会话完成时自动返回并唤醒审查。`dsh_send_task(wait=true, timeout_sec=120)` 仍可用于短任务，但一次只等待一个不超过 120 秒的区段。DeepSeek Harness 界面会实时显示执行过程。不要让模型自行猜测项目/会话 ID，也不要在归属不确定时更换目标。

### 3. 协同闭环

```text
用户选择项目
  → dsh_list_workspaces → dsh_list_sessions(workspace) 确认会话
  → dsh_bind_session 或（用户授权时）dsh_create_session(bind=true)
  → dsh_health
  → dsh_send_task(..., wait=false) 发送任务单 / 返修单，记录 turn_id
  → DSH 桌面端实时执行
  → Antigravity 原生后台任务：wait_cli.py --session <id> --timeout 3600
  → 后台任务退出码 0 且 completed=true / status=idle
  → Antigravity 红队审查真实 diff / 源码 / 测试证据
      ├─ 通过 → 记录 turn_id 与审查结论，推进下一棒
      └─ 不通过 → 发送返修单（单任务自动返修最多 2 次）
                    └─ 第 2 次返修后仍不通过 → 停止自动循环，向人类汇报
```

完整工作流与停止条件见 [`packages/antigravity-plugin-dsh-bridge/skills/dsh-bridge/SKILL.md`](packages/antigravity-plugin-dsh-bridge/skills/dsh-bridge/SKILL.md)。

## 配置

### DeepSeek Harness 端

插件包内 `cordis.patch.yml` 中该行的 `config` 就是 Cordis 插件配置（安装脚本原样复制包内文件）：

```yaml
- insert:
    - id: dsh-bridge
      name: dsh-plugin-commander-bridge
      config:
        # 默认空配置：端口 17890、默认配置文件路径
        # 可选：port: 17890
        # 可选：configPath: <绝对路径或相对 DSH 工作目录的路径>
        # 可选：defaultSessionId: <Cordis 默认会话回退值>
```

该行位于插件包自己的 bundle patch，不是 profile 根的 `cordis.patch.yml`；不要到 profile 根文件里再添加同 `id` 行。需要自定义配置时，优先用环境变量 `DSH_BRIDGE_PORT` 或 `commander-bridge.json` 的 `port`；也可以修改源码包内的 `cordis.patch.yml` 后重新安装（脚本重装会覆盖已安装包内的副本）。

端口优先级：插件的 `config.port` > 环境变量 `DSH_BRIDGE_PORT` > 已存在配置文件中的 `port` > `17890`。
`configPath` 可选，用于指定自定义配置文件位置（绝对路径或相对于 DSH 进程工作目录的路径；不会展开 `~`）；环境变量 `DSH_BRIDGE_CONFIG` 同理。
`defaultSessionId` 是 Cordis 插件配置里的**回退**会话：仅当配置文件中从未写过 `default_session_id` 时才生效；通过 `dsh_bind_session` / `PUT /binding` 写入的手动绑定优先，显式 `null` 会抑制回退。它不会在未绑定时被复制进配置文件。

首次启动时，若配置文件不存在，插件会自动生成：

```json
{
  "host": "127.0.0.1",
  "port": 17890,
  "token": "<64 位十六进制随机 Token>"
}
```

- `host` 始终固定为 `127.0.0.1`（即使文件里写了 `localhost`，实际连接也走 IPv4 回环）。
- `token` 使用 `crypto.randomBytes(32).toString('hex')` 生成；已有配置中的 Token 若有效则复用，不满足长度要求则重新生成。
- 配置以原子方式写入；在支持的平台上权限尽力设为 `0600`。畸形 JSON 不会被静默覆盖，插件会报错并保留原文件。
- **不要提交、粘贴或打印该文件**。需要轮换 Token 时，先停止 DeepSeek Harness，再修改或删除配置中的 `token` 后重启。MCP 端每次工具调用都会重新读取配置，不需要保存 Token 副本。

绑定成功后，同一文件会以原子方式增加 `default_workspace` 与 `default_session_id`（其余字段保留）：

```json
{
  "host": "127.0.0.1",
  "port": 17890,
  "token": "<64 位十六进制随机 Token>",
  "default_workspace": "<项目路径>",
  "default_session_id": "<会话 id>"
}
```

- `GET /binding` 读取当前绑定；`PUT /binding` 或 MCP `dsh_bind_session` 校验会话存在并原子持久化；`dsh_create_session(bind=true)` 自动绑定新会话。
- 绑定是**单机默认目标**，不改变 DSH 会话内容，也不会自动切换正在运行的会话；用户指定别的会话时始终以用户指定为准（可传入 `session_id` 或重新绑定）。

### Antigravity 端（MCP Server）

`mcp_server.py` 读取配置的优先级：

1. 环境变量 `DSH_BRIDGE_CONFIG` 指向的 JSON 文件；
2. 否则默认为 `~/.dsh/commander-bridge.json`。

配置必须使用回环 `host`（`127.0.0.1` 或 `localhost`）、合法端口 `1..65535` 和非空 `token`。MCP 进程与 `wait_cli.py` 只把 Bearer Token 发往 `http://127.0.0.1:<port>`，不会向模型回显 Token；若服务端响应意外包含 Token，会在输出前替换为 `[REDACTED]`。

`mcp_config.json` 使用 `${PLUGIN_ROOT}` 相对定位 MCP Server：

```json
{
  "mcpServers": {
    "dsh-bridge": {
      "command": "python",
      "args": ["${PLUGIN_ROOT}/server/mcp_server.py"]
    }
  }
}
```

请确保 `python` 在 Antigravity 进程的 `PATH` 中（Python 3.10+）。

## REST API（仅 127.0.0.1）

所有接口都要求：

```http
Authorization: Bearer <token>
Host: 127.0.0.1:<port>   # 或 localhost:<port>
```

并且**拒绝任何带有 `Origin` 头的请求**（降低浏览器跨站调用风险）。不发送 CORS 响应头。

| 方法与路径 | 说明 |
|---|---|
| `GET /health` | `{ ok: true, version, pid, uptime_sec }` |
| `GET /workspaces` | 聚合已有项目：`{ ok: true, workspaces: [{ path, name, session_count, running_count, last_updated_at }] }`；Windows 路径变体按规范化键去重 |
| `GET /sessions` | `{ ok: true, sessions: [{ id, title, workspace, status: "idle" \| "running", updated_at }] }`；可加 `?workspace=<项目路径>` 按规范化后的项目路径精确过滤 |
| `POST /sessions` | 入参 `{ "workspace": "<已有项目目录>", "title"?: "<自定义标题>" }`；在指定项目中创建会话并设置标题，返回 `{ ok: true, session_id, title, workspace, status: "idle" }` |
| `GET /binding` | 读取持久化默认绑定：`{ ok: true, default_workspace, default_session_id }`（未绑定时为 `null`） |
| `PUT /binding` | 入参 `{ "session_id": "<id>" \| null, "workspace"?: "<项目路径>" }`；校验会话存在后持久化绑定，返回 `{ ok: true, default_workspace, default_session_id }`；`session_id: null` 表示显式解绑并清除项目 |
| `POST /sessions/:id/send` | 入参 `{ "prompt": "...", "request_id"?: "..." }`；成功后注入会话并触发执行，返回 `{ ok: true, session_id, turn_id, status: "running" }` |
| `GET /sessions/:id/wait?timeout_sec=3600` | 阻塞等待会话回到空闲或超时；不发送任何新提示词；`timeout_sec` 默认 3600、最大 86400 |

`GET /sessions?workspace=` 与 `GET /workspaces` 使用同一套路径规范化：Windows 路径统一分隔符、去掉多余/尾随分隔符、盘符大写，比较键忽略大小写；POSIX 路径保留大小写。空 `workspace` 参数返回 `400 INVALID_REQUEST`，不存在的项目只是返回空会话列表。

`POST /sessions` 语义：

- `workspace` 必须是已存在目录；已登记的 DSH 项目直接复用，未登记但存在的目录首次使用时注册为项目；目录不可访问返回 `404 WORKSPACE_NOT_FOUND`；
- 官方 DSH 的 `create({ cwd })` 不会把新会话挂到项目，因此桥接层先用 `workspaceRegistry.create` 取得 `workspaceId`，再调用 `sessionController.create({ workspaceId })`；标题通过 `sessionController.rename` 设置；
- 标题经 DSH 规范化后若不含可见字符，返回 `400 INVALID_TITLE`；此时新会话已经创建，响应会带 `session_created: true` 与 `session_id`，调用方应直接使用或绑定该会话，不要重复创建；
- 返回的是创建结果，不自动绑定；自动绑定由 MCP 的 `dsh_create_session(bind=true)` 调用 `PUT /binding` 完成。

`PUT /binding` 语义：

- `session_id` 非空时必须存在，否则 `404 SESSION_NOT_FOUND`；传 `workspace` 时必须与该会话所属项目一致，否则 `400 WORKSPACE_MISMATCH`；省略 `workspace` 时由桥接层推导；
- `session_id: null` 表示显式解绑（此时不允许再传 `workspace`），并把 `default_workspace` 与 `default_session_id` 都写为 `null`；
- 绑定写入与 Token/端口位于同一个 `commander-bridge.json`，使用原子替换并保留其他字段。

`POST /send` 语义：

- 会话不存在 → `404 { ok: false, error: "SESSION_NOT_FOUND" }`；
- 会话已在运行，或该会话已有桥接层在途轮次 → `409 { ok: false, error: "SESSION_BUSY" }`；
- 成功 → 任务通过 DSH 官方 `prompt`（`mode: "queue"`）注入，桌面 UI 可见；
- `turn_id` 默认是桥接层生成的随机 UUID（若调用方传了 `request_id` 则复用），它也是传给 DSH 的 `requestId`，用于追踪同一轮任务。

`GET /wait` 语义：

- 完成：`{ ok: true, session_id, status: "idle", completed: true, elapsed_sec, last_assistant_message }`；
- 超时：`{ ok: true, session_id, status: "running", completed: false, timed_out: true, elapsed_sec }`；
- 需要人工审批/输入：`{ ok: true, session_id, status: "running", completed: false, timed_out: false, input_required: true, pending_input: [...], elapsed_sec }`。

`timeout_sec` 必须为 `> 0` 且 `<= 86400`，否则 `400 INVALID_TIMEOUT`。请求体上限 1 MiB，JSON 必须为对象且 `prompt` 非空。其他常见状态码：`401 UNAUTHORIZED`、`403 FORBIDDEN`、`405 METHOD_NOT_ALLOWED`、`413 PAYLOAD_TOO_LARGE`、`415 UNSUPPORTED_MEDIA_TYPE`、`500 INTERNAL_ERROR`、`503 SHUTTING_DOWN`。

## MCP 工具

| 工具 | 参数 | 行为 |
|---|---|---|
| `dsh_health` | 无 | 检查本地 bridge 在线与鉴权是否通过。 |
| `dsh_list_workspaces` | 无 | 聚合已有项目（`path`、`name`、`session_count`、`running_count`、`last_updated_at`），供先选项目。 |
| `dsh_list_sessions` | `workspace`（可选） | 列出 DSH 会话，可按项目路径精确过滤，供用户选择与绑定。 |
| `dsh_create_session` | `workspace`（必填）、`title`（可选）、`bind`（默认 `true`） | 在指定项目内创建会话并设置标题；`bind=true` 时自动持久化为默认绑定。仅在用户明确授权时使用。 |
| `dsh_get_binding` | 无 | 读取持久化默认绑定。 |
| `dsh_bind_session` | `session_id`（必填）、`workspace`（可选） | 校验会话存在并持久化默认绑定；省略 `workspace` 时由 bridge 推导项目。 |
| `dsh_send_task` | `session_id`（可选，省略则用默认绑定）、`prompt`（必填）、`wait`（默认 `false`）、`timeout_sec`（默认 `120`，最大 `120`） | 发送任务并立即返回 `turn_id`；`wait=true` 也只做一次最多 120 秒的等待。 |
| `dsh_wait_session` | `session_id`（可选，省略则用默认绑定）、`timeout_sec`（默认 `120`，最大 `120`） | 只继续等待，**绝不发送新提示词**；单次 MCP 调用最多 120 秒。 |

工具返回正文是 JSON 文本。工具级失败带 `isError: true` 和 `{ "ok": false, "error": "...", "message": "..." }`；协议层参数错误（例如缺少必填参数）以 JSON-RPC error 返回。

关键结果语义：

- `timed_out: true`：轮次尚未完成，**不是失败**；应继续等待（短等待用 `dsh_wait_session`，长时间用后台 `wait_cli.py`），而不是重发任务。
- `input_required: true`：DSH 在等待桌面端审批/回答；应停下并汇报人类处理，不要绕过或重发。
- `NO_BOUND_SESSION`：省略 `session_id` 且没有可用默认绑定时返回；先 `dsh_list_sessions` + `dsh_bind_session`，或显式传 `session_id`。
- `dsh_create_session` 创建成功但设置标题或自动绑定失败时，错误结果带 `session_created: true`、`session_id`（以及可用的 `workspace` / `title`），并提示改用 `dsh_bind_session` 完成绑定或直接使用该会话；**不要重复创建**。

如果 `dsh_send_task(wait=true)` 已经成功把任务交给 DSH，但随后的等待请求失败，工具错误结果会附加 `send_accepted: true`、`session_id`、`turn_id`，并明确提示不要重发；此时改用 `dsh_wait_session` 或后台 `wait_cli.py` 继续等待。这条保护避免“等待失败 → 重发 → 重复施工”。

### 原生后台等待 CLI

`server/wait_cli.py` 是纯 Python 标准库脚本，供 Antigravity 以原生后台任务运行，不占用 MCP 工具调用：

```text
python "<PLUGIN_ROOT>/server/wait_cli.py" --session "<session_id>" --timeout 3600
```

- 读取同一份 `commander-bridge.json`（或 `DSH_BRIDGE_CONFIG`）；`--session` 可省略以使用默认绑定；不会把 Token 放进命令行或输出。
- 内部按每段最多 120 秒循环调用 `GET /sessions/:id/wait`，直到完成、需要人工输入或总预算耗尽；每段不轮询。
- 结束时只打印一份脱敏 JSON 摘要（附 `segments` 与 `total_elapsed_sec`）：退出码 `0` = 完成（仍需核对 `completed=true` 且 `status="idle"`）、`1` = 超时/bridge 或协议错误、`2` = `input_required` 需人工审批/回答、`130` = 被中断。
- 超时或错误时不要重发任务；围绕同一会话继续等待或向人类汇报。

## 安全设计摘要

| 威胁/风险 | 设计 |
|---|---|
| 被局域网/公网访问 | 监听地址固定 `127.0.0.1`；Python 客户端也固定连接 `127.0.0.1`。 |
| 浏览器跨站调用 | 拒绝任何 `Origin` 头；不返回 CORS 允许头；校验 `Host`。 |
| 无鉴权/弱鉴权 | 首次启动生成 256-bit 随机 Token；每个请求常量时间比较 `Authorization`；长度不同也做填充比较。 |
| 凭据泄露到模型或日志 | 从不读取 `.credentials.yaml` 或 API Key；Token 不出现在 HTTP 响应、MCP 文本、stderr 或错误消息中；遥测/调试日志只记录错误类型；服务端响应里的意外 Token 会被 `[REDACTED]`。 |
| 代理/重定向外泄 | 纯 Python 客户端禁用环境代理（`ProxyHandler({})`）并拒绝 HTTP 重定向。 |
| 并发撞车 | 会话运行中再发送返回 `409 SESSION_BUSY`；桥接层用内存中的 active-turn 槽位防止两个调用方并发注入同一会话。 |
| 重复施工 | 等待超时只返回运行状态，不自动重发；发送成功但等待失败时带 `send_accepted` 标志，提示用 `dsh_wait_session`。 |
| 误认历史消息 | 发送前记录 DSH 游标 `baselineSeq`；等待只认该游标之后的记录/事件，避免把旧轮回复当成本轮结果。 |
| 请求过大/挂起 | 1 MiB 请求体上限；等待\<MAX 24h；客户端断开或插件卸载会中止等待并清理监听。 |
| 误覆盖用户配置 | 安装脚本先校验目标归属与登记冲突，再备份；只增改 profile `package.json` 中本插件的 `dependencies` / bundle 项，只移除旧版受管块；非本地或指向其他位置的同名安装会在改动前中止；写入失败自动回滚。卸载只移除本地 `file:` / `link:` 登记、旧版受管块和自己的插件目录；遇到非本地安装、未受管同名 `id` 或非本插件目录时保留并警告。 |

绝对红线：本仓库不含、也不得加入任何本机用户名、个人绝对路径、真实会话 ID、真实 Token 或 API 凭据。

## DeepSeek Harness Cordis API 兼容性

当前实现只依赖 Cordis 服务注入与官方 `sessionController` / `workspaceRegistry` 服务 API，不导入 DSH 私有路径，也不依赖私有包：

```ts
export const inject = ['sessionController', 'workspaceRegistry'];
```

运行时用能力检查确认 `sessionController` 具备 `create / rename / list / state / prompt / wait / observeState`，且 `workspaceRegistry.create` 存在；缺少任一服务时插件不会带病启动（真实 DSH 提供这两个服务，测试使用结构兼容的 fake）。使用的契约（按 DSH 0.4.0-rc.2 核实）：

```ts
create({ workspaceId?, cwd?, sessionId?, agentPreset? }):
  Promise<{ sessionId, agentPreset? }>
rename({ sessionId, title }): Promise<{ title, seq }>
list({ cursor? }, signal): Promise<{ items: SessionSummary[] }>
state({ sessionId }, signal): Promise<{ cursor, active, running, pendingInput }>
prompt({ requestId, sessionId, mode: 'queue' | 'steer',
         content: [{ type: 'text', text }] }, signal): Promise<{ accepted: true }>
wait({ sessionId, timeoutMs?, afterSeq?, maxMessages? }, signal):
  Promise<{ reason: 'idle' | 'input-required' | 'timeout',
            state, output: { records } }>
observeState({ sessionId }, signal): AsyncIterable<SessionState>
events?({ address: { kind: 'session', sessionId }, throughSeq?, maxMessages? }, signal):
  Promise<{ records }>

// workspaceRegistry（用于把新会话挂到项目）
create(path, title?): Promise<{ id, defaultEnvironmentId?, ... }>
environments?: { mainDirectory(environmentId): string }
```

其他实现要点：

- DSH `sessionController.create({ cwd })` 只创建会话，不会把会话挂到 Workspace；因此创建流程是 `workspaceRegistry.create(path)` → `sessionController.create({ workspaceId })` → 可选 `rename({ sessionId, title })`。`workspaceRegistry.create` 对已登记目录返回已有项目，对存在但未登记的目录按 DSH 规则首次登记；目录不可访问会映射为 `WORKSPACE_NOT_FOUND`。
- 插件导出的 `Config` 是原生 Schemastery `z.object({ port, configPath, defaultSessionId })` schema，DSH 配置检查器可以投影这些字段；`defaultSessionId` 只是文件未写入 `default_session_id` 时的回退值。
- 通过 `ctx.effect(...)` 注册启动逻辑并返回清理函数；卸载/禁用时中止在途等待、关闭监听、清空 active-turn 状态。
- DSH 0.4.0-rc.2 的 `prompt` 只返回 `{ accepted: true }`，所以 `turn_id` 由桥接层在发送时生成/接收 `request_id` 得到，并作为 `requestId` 传给 DSH；后续 `/wait` 的结果会合并回该 `turn_id`。
- `wait` 是事件驱动阻塞，不使用 `sleep` 轮询；在“提示词刚入队但 agent 仍在维护阶段”的竞态下，桥接层要求看到本轮运行的证据（新的 assistant 记录、观察到 `running`、或基线游标之后的 `turn/end` 事件）才会报告 `completed=true`。
- `sessionController.rename` 按 DSH 规则规范化标题，规范化后为空会返回 `session/title-invalid`，桥接层映射为 `INVALID_TITLE`。
- 若未来的 DSH 版本改变这些方法签名或返回结构，`session-adapter.ts` 需要同步更新；加载时的能力检查会尽早暴露不兼容。

## 测试

### TypeScript（DSH 插件）

```powershell
cd packages/dsh-plugin-commander-bridge
npm install
npm test
```

当前覆盖 **51 个**测试（`node:test`）：

- 配置：创建、幂等、端口优先级、自定义路径、非法 JSON/端口/Token、短 Token 轮换、持久化绑定读取/写入/显式解绑、`defaultSessionId` 回退与文件字段保留；
- 适配器：会话枚举、404/409、发送+等待本轮新回复（不误取旧回复）、超时保持锁、`input_required`、维护阶段竞态、事件 `turn/end`、中止、并发忙；在指定项目中按 `workspaceId` 创建会话并设置标题、无标题创建、目录不可访问的错误映射；
- HTTP：无 Token/错 Token 401、`Origin` 与非本机 Host 403、404/409、非法超时、405/415/413/400、经 URL 编码的会话 ID、等待被 stop 中止、Token 不回显、会话列表；`/workspaces` 聚合与 Windows 路径去重、`/sessions?workspace=` 过滤、`POST /sessions`、`GET/PUT /binding` 校验与持久化、`WORKSPACE_MISMATCH`；
- 项目模块：Windows/POSIX 路径规范化、聚合计数与最近更新时间、按项目过滤。
- 元数据：`package.json` 的 `icon` / `locale` / `exports` / `files` 与 bundle patch 结构，并通过 Node 子路径解析服务确认 locale 与 icon 导出可用，保证 DSH 插件列表能读取本地化标题、简介和图标。

### Python（Antigravity MCP + 回环 E2E）

```powershell
cd packages/antigravity-plugin-dsh-bridge
python -m unittest discover -s tests -v
```

当前覆盖 **45 个**测试：

- 单元：配置加载、路径/环境变量、非回环 host 拒绝、端口/Token 校验、畸形 JSON 不泄露内容；初始化版本协商、8 个工具的目录与参数约束、通知无响应、未知方法/工具错误；超时格式与 Token 脱敏；`wait` 工具参数硬上限 120 秒；`wait_cli` 分段、最终段缩短、停止条件与参数校验；
- 端到端（子进程 MCP stdio Server + 本地 Mock Bridge）：`initialize` / `notifications/initialized` / `ping` / `tools/list`、8 个工具的成功路径、`wait=false` + `dsh_wait_session`、项目聚合与过滤、创建/绑定/默认绑定发单、创建成功但绑定失败的恢复提示、并发工具调用与 stdout 不交错、超时不是错误、`input_required`、409/404、发送后等待失败带 `send_accepted`、Token 脱敏、配置/鉴权失败、JSON-RPC 错误（-32600/-32601/-32602/-32700）、批量请求、协议错误后连接仍可用、`wait_cli` 后台分段与脱敏。

### Windows 安装 / 卸载脚本

先构建 DSH 插件（`npm run build`），然后运行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\tests\test-install.ps1
```

当前覆盖 **87 条断言**：本地 bundle 登记与旧 patch 迁移、重复安装幂等、非受管 patch / 非本地或指向其他位置的本地 dependency 冲突时不改任何文件、备份、卸载只清理自己的登记并保留其他插件与凭据文件、非本地安装的保留等。测试脚本默认使用 `powershell.exe`（Windows PowerShell 5.1）作为子进程，也可用 `-PowerShellExe pwsh` 指定。

### 插件清单校验（可选）

```powershell
agy plugin validate .\packages\antigravity-plugin-dsh-bridge
```

预期识别到 1 个 `mcpServers`、1 个 `skills`，无错误；`agy` 1.6.0 可能给出“no logo”的非阻塞 note（本仓库的 `plugin.json` 只保留官方基础字段，不含非官方字段）。

## 常见问题排查

| 现象 | 排查思路 |
|---|---|
| `dsh_health` 返回 `UNAUTHORIZED` / HTTP 401 | 确认 Antigravity 与 DSH 读取同一个 `~/.dsh/commander-bridge.json`（或 `DSH_BRIDGE_CONFIG` 指向的文件）；如刚轮换 Token，重启 DSH 使其写入新配置。 |
| HTTP 403 `FORBIDDEN` | 请求带了 `Origin` 头（浏览器/跨站调用），或 `Host` 不是 `127.0.0.1:<port>` / `localhost:<port>`。本桥不开放给浏览器跨域访问，请从 MCP 工具调用。 |
| `SESSION_BUSY` / 409 | 目标会话已有任务在跑，或桥接层有在途等待。不要重发；先用 `dsh_wait_session`（每次 ≤120 秒）或后台 `wait_cli.py` 等待，仍无法解决就向人类汇报。 |
| `SESSION_NOT_FOUND` / 404 | 用 `dsh_list_workspaces` + `dsh_list_sessions(workspace=...)` 重新核对项目、会话 ID、标题和工作区；不要猜测或擅自改发到别的会话。 |
| `WORKSPACE_NOT_FOUND` / 404 | `dsh_list_workspaces` 确认项目路径存在且可访问；创建会话的路径必须在运行 DSH 的机器上真实存在。 |
| `INVALID_TITLE` / 400 | 标题经 DSH 规范化后没有可见字符；换一个包含可见字符的标题，不要用纯空白/不可见字符。若结果同时带 `session_created: true`，新会话已经存在，用其 `session_id` 继续，不要重复创建。 |
| `NO_BOUND_SESSION` | 省略 `session_id` 但没有默认绑定；先 `dsh_list_sessions` 后用 `dsh_bind_session` 绑定，或在调用中显式传 `session_id`。 |
| `dsh_create_session` 返回 `session_created: true` 且标题/绑定失败 | 新会话已经存在；用错误里的 `session_id` 调 `dsh_bind_session` 完成绑定或直接使用该会话，**不要再次创建**。 |
| 工具返回 `timed_out: true` | 任务仍在跑，不是错误。单次 `dsh_wait_session` 最多 120 秒；长时间等待用后台 `wait_cli.py` 循环分段，不要重发。 |
| 工具返回 `input_required: true` | DSH 正在等待桌面端审批或回答问题；请人类处理，处理后再继续等待，不要绕过。 |
| 发送后等待报错且带 `send_accepted: true` | 任务已经被接受；记录 `turn_id`，用 `dsh_wait_session` 或后台 `wait_cli.py` 继续等待，不要重发。 |
| 插件没有启动 / 工具不存在 | 检查 profile `package.json` 的 `dependencies` 是否含 `dsh-plugin-commander-bridge`、`dsh.profile.bundles` 是否含同名项；检查 `node_modules/dsh-plugin-commander-bridge` 是否含 `lib/index.js`、`cordis.patch.yml`、`locale`、`assets/icon.svg`；重启 DSH。旧版本还要确认 profile 根 `cordis.patch.yml` 没有残留的同名未受管行。查看 DSH 日志中是否有 `dsh-bridge failed to start`。 |
| 端口被占用 | 设置插件 `config.port` 或环境变量 `DSH_BRIDGE_PORT`，重启 DSH；确认 `commander-bridge.json` 的 `port` 和 Antigravity 端读取到的配置一致。 |
| Antigravity 中看不到 `dsh_*` 工具 | 确认插件目录在 `.gemini/config/plugins/dsh-bridge`、MCP 服务器状态为已连接、`python` 在 PATH 中、`mcp_config.json` 的 `${PLUGIN_ROOT}` 能解析到 `server/mcp_server.py`；重新加载 MCP。 |
| 出现 `[REDACTED]` | 说明服务端响应里意外出现了 Token，已被客户端脱敏。不要追问或复述该值，停止相关操作并向人类汇报。 |
| DSH 升级后插件不工作 | 对照“DeepSeek Harness Cordis API 兼容性”核对 `sessionController` / `workspaceRegistry` 的方法签名与返回结构；必要时更新 `src/session-adapter.ts` 并重跑测试。 |
| `npm` / `python` 找不到 | 安装 Node.js 22+ / Python 3.10+ 并加入 PATH；已有构建产物时可使用 `install.ps1 -SkipBuild`。 |
| `index.ts` 编译失败 | 进入 `packages/dsh-plugin-commander-bridge` 执行 `npm install` 后 `npm run build`，查看 TypeScript 错误。 |

## 卸载

```powershell
# 移除本地 bundle 登记、DSH 插件包与 Antigravity 插件；默认保留桥接配置（含 Token）
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\uninstall.ps1

# 同时删除 ~/.dsh/commander-bridge.json
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\uninstall.ps1 -RemoveConfig
```

卸载脚本只删除自己安装的目录和 profile `package.json` 中的本地 `file:` / `link:` 登记与 bundle 项，并移除旧版受管块；遇到非本地 dependency 安装、未受管的同名 `id: dsh-bridge` 行或不属于本插件的目录会保留并警告，绝不会删除其他插件、其他登记或任何凭据文件。被卸载修改的 `package.json` / `cordis.patch.yml` 会先备份到 `%USERPROFILE%\.dsh\backups\dsh-bridge\uninstall-<timestamp>`。

## 设计边界与说明

- 本工具是**单机单用户**的本地协同桥，不是通用远程执行平台；不要把端口或配置暴露到网络。
- 不会擅自创建新会话，也不会自动切换目标会话；创建仅限人类明确授权、且在选定的已有项目内进行，发送前仍须通过 `dsh_list_workspaces` / `dsh_list_sessions` 核对归属。默认绑定只是单机便捷目标，用户显式指定的 `session_id` 优先。
- MCP 工具调用保持轻量：`dsh_send_task` 默认不等待，单次等待类工具最多 120 秒；长时间无人值守等待由 Antigravity 原生后台任务 `wait_cli.py` 分段完成，后台任务结束后再唤醒审查，不占用模型上下文轮询。
- 完成判定以 DSH 官方事件/游标证据为准：`completed=true` 且 `status=idle` 才进入审查；`timed_out`、`input_required` 与任何错误都不是完成。
- 桥接层不替代 Antigravity 的审查责任：施工结果必须由总指挥官基于真实 diff、源码和测试证据做红队审查。
- `SKILL.md` 的自动返修上限默认 2 次，是人类授权的防死循环护栏；第 2 次返修后仍不通过必须停下汇报，不能擅自继续循环。

## 许可

[MIT](LICENSE)
