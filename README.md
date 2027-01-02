# dsh-bridge

开源的双端协同插件：**Antigravity（总指挥官 / 裁决者）↔ DeepSeek Harness（施工执行者）**，并可选接入 Codex 作为独立红队审查者，形成三权分立闭环。

Antigravity 通过标准 MCP 工具按**项目 → 会话**的层级选择目标，把任务单发给用户**指定**的 DeepSeek Harness 会话（也可以按用户授权创建并绑定会话），DeepSeek Harness 桌面界面实时可视化执行；执行完毕后由原生后台等待任务自动回传并唤醒 Antigravity 审查。审查不通过可自动发返修单；返修不设固定次数上限，持续返修直到通过独立审查 `PASS`，仅在无进展死循环、会话退化、桥接离线、需人工输入或不可逆风险时安全停机向人类汇报，严防无限循环。

v0.4.0 起，加入 DSH 施工 × Codex 独立红队审查的三权分立闭环：新增 11 个与 `dsh_*` 对称的 `codex_*` 工具（`codex_health` / `codex_list_workspaces` / `codex_list_sessions` / `codex_list_models` / `codex_create_session` / `codex_get_binding` / `codex_bind_session` / `codex_set_session_model` / `codex_send_task` / `codex_wait_session` / `codex_delete_session`），审查会话默认 `sandbox_mode="read-only"`；`wait_cli.py` 新增 `--backend codex`（默认 `dsh` 保持兼容）；`SKILL.md` 7.1 规定新棒开新 Codex 命名会话、同棒复审留在原会话自动 `resume`、合入 `main` 后按规则安全清理旧会话、`CODEX_NOT_FOUND` 时回落总指挥官亲自审查。最小用法：`codex_list_workspaces` → `codex_list_models` 选型 → `codex_create_session(workspace, title, sandbox_mode="read-only")` → `codex_send_task(wait=false)` → `wait_cli.py --backend codex --session <id>` → `codex_wait_session` / 复审 → 合入后按规则 `codex_delete_session`。

v0.3.3 起，会话顶部标签栏新增「桥接 / Bridge」页（与「对话 | 轨迹 | 上下文 | 用量 | 编队」并排）并复用插件设置页的同一配置面板，同时修复严格 Cordis 注入下打开设置页时报 `cannot get property "remote:dshBridge" without inject` 的故障；v0.3.2 起，Windows 热更新改为原位文件级镜像同步（不再整目录删除可能被占用的插件目录，失败时可原位回滚）、新增 macOS/Linux `bash` 安装/卸载脚本、DSH 设置面板支持二次确认删除空闲且未绑定的会话，并在会话列表只读透传 DSH 原生 Token 占用统计（`token_usage`）；v0.3.1 起，新增安全旧会话清理（`DELETE /sessions/:id` 与 MCP `dsh_delete_session`，仅限空闲且非当前默认绑定的会话）、MCP 模型选择的可选 `provider` 消歧、跨项目通用协同内核与九大厂商自适应参考手册；v0.3.0 起，DeepSeek Harness 插件详情「设置」页内置可视化配置面板，会话模型与思考档位严格取自 DSH 当前模型目录，后台 `wait_cli.py` 在总预算内自动跨过单段 `BRIDGE_TIMEOUT`。

> 仅本机回环通信、仅 Bearer Token 鉴权、不读取任何模型 API 凭据文件。适合个人桌面自动化，**不用于公网暴露或多人共享**。

## 特性

- 📡 纯本地双端：Cordis 插件启动 `127.0.0.1:17890` HTTP API；Antigravity 端是纯 Python 标准库 MCP stdio Server，零第三方依赖。
- 🔐 默认安全：强随机 256-bit Token；常量时间比对；拒绝任何 `Origin` 头；拒绝非本机 `Host`；Python 客户端禁用系统代理并拒绝 HTTP 重定向。
- 🗂️ 先选项目再选会话：聚合已有 DSH 项目（Windows 路径规范化去重），按项目过滤会话；可在指定项目内创建带标题的新会话，也可持久化默认项目/会话绑定。
- 🎛️ DSH 内可视化配置：插件详情「设置」页与会话顶部「桥接 / Bridge」标签页共用同一面板，直接查看桥接监听端口/版本、选择默认项目与会话、在选定项目下新建命名会话，并可对空闲且非当前默认绑定的会话进行二次确认删除；绑定与 `commander-bridge.json` 双向一致，页面与 DOM 永远拿不到 Bearer Token。
- 🧠 严格基于 DSH 现有模型：`GET /models` 只读 `modelController.catalog()` 并返回脱敏元数据；创建会话可指定模型/思考档位，空闲会话可切换模型，未知模型返回 `MODEL_NOT_FOUND`，运行中会话返回 `409 SESSION_BUSY`。
- 🧹 安全清理旧会话：`DELETE /sessions/:id`、MCP `dsh_delete_session` 与 DSH 设置面板的删除按钮只删除空闲且不是当前默认绑定的会话；运行中返回 `409 SESSION_BUSY`，当前绑定返回 `409 SESSION_BOUND`，不存在返回 `404 SESSION_NOT_FOUND`；DSH 运行时没有原生删除能力时返回 `501 SESSION_DELETE_UNSUPPORTED`，绝不伪造成功。
- 🏷️ 模型消歧：MCP `dsh_create_session` / `dsh_set_session_model` 支持把可选 `provider` 透传给 HTTP，解决跨提供商同名模型的歧义。
- 🧭 跨项目协同内核：`SKILL.md` 沉淀会话归位/命名/安全清理、20% 边界/80% 实现、≤400 行切片、默认 FAIL 验收、DSH 施工 × Codex 独立红队的三权分立闭环、四把手术刀审查与 P0/P1/P2 分层裁决；按需读取 `references/model-profiles.md` 的九大厂商逐型号档位、缓存差异与审查加成手册。
- 🛡️ 异构红队：11 个 `codex_*` 工具与 `dsh_*` 语义对称，统一经 `codex_bridge.py` 调用 Codex CLI；审查会话默认 `sandbox_mode="read-only"`；新棒独立审查开新 Codex 命名会话，同棒复审留在原会话自动 `resume` 复用前缀缓存；Codex 离线（`CODEX_NOT_FOUND`）时回落总指挥官亲自审查。
- ⏳ 不阻塞 MCP：`dsh_send_task` / `codex_send_task` 默认立即返回 `turn_id`；单次 `dsh_wait_session` / `codex_wait_session` 最多 120 秒；长时间等待交给 Antigravity 原生后台任务 `server/wait_cli.py`（`--backend dsh|codex`），完成后再唤醒审查。
- 🛟 后台等待容错：DSH 后端的 `wait_cli.py` 单段 `/wait` 偶发 `BRIDGE_TIMEOUT` 时，在总预算未耗尽且会话仍存在的条件下检查状态并自动续等下一段，不把单段超时误报为任务失败。
- 🧵 不撞车：会话运行中再次 `send` 返回 `409 SESSION_BUSY`；在途等待不轮询、不消耗模型额度。
- 👀 实时可见：任务直接注入 DeepSeek Harness 会话，桌面 UI 像用户发送一样显示执行过程。
- ✅ 可靠完成判定：等待基于 DSH 官方 `sessionController` 事件流与游标，不会把上一轮的历史消息误当成本轮回复；超时、等待审批（`input_required`）与真正完成互相区分。
- 🔁 持续返修：内置 `SKILL.md` 协同纪律；返修不设固定次数上限，仅在无进展死循环/会话退化/桥接离线/需人工输入/不可逆风险时安全停机。
- 🧰 跨平台一键脚本：Windows（PowerShell）与 macOS/Linux（`bash`）均可构建、备份、把插件注册为 DSH 本地 bundle 并安全卸载；热更新原位同步文件，不删除可能被占用的目标目录，只维护自己的登记项，不覆盖其他插件配置。
- 🧪 完整自验：TypeScript 单元测试（87 个）+ Python MCP 单元/端到端回环测试（86 个）+ Windows 安装/卸载脚本测试（130 条断言）；使用本地 Mock Bridge 与隔离的假 Codex CLI，不需要真实 DSH 会话、真实 Codex 或真实 Token。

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
│ server/codex_bridge.py（Codex 适配）  │
└──────────────────┬───────────────────┘
                   │ HTTP 127.0.0.1:17890
                   │ Authorization: Bearer <token>
┌──────────────────▼───────────────────┐
│ dsh-plugin-commander-bridge（Cordis） │
│ index.ts → server.ts                 │
│  ├─ session-adapter.ts               │
│  ├─ model-adapter.ts                 │
│  ├─ ui-control.ts / remote-service.ts│
│  └─ config.ts / workspace.ts         │
│ inject: ['sessionController',         │
│  'workspaceRegistry','modelController']│
│ dsh.client: client/index.js           │
│  └─ plugins.bundle.settings 设置面板   │
└──────────────────┬───────────────────┘
                   │ host 进程内官方服务 + DSH 同源 Remote
┌──────────────────▼───────────────────┐
│ DSH 插件详情「设置」页 + 会话 + 桌面 UI │
└──────────────────────────────────────┘
```

审查侧：`server/codex_bridge.py` 以子进程调用 Codex CLI 的 `codex exec` / `codex exec resume`（默认 `--sandbox read-only`），状态保存在 Codex home 下的 `commander-bridge.json`，与 DSH HTTP 桥相互独立；Codex 不可用时红队回落总指挥官亲自审查。

配置发现：DeepSeek Harness 插件首次启动时生成 `~/.dsh/commander-bridge.json`（Windows 下即 `%USERPROFILE%\.dsh\commander-bridge.json`），MCP Server 与 `wait_cli.py` 读取同一文件。Codex 审查侧使用 Codex home（默认 `~/.codex/`，可用 `DSH_BRIDGE_CODEX_HOME` 隔离）下的 `commander-bridge.json`，由 `codex_*` 工具与 `wait_cli.py --backend codex` 自动读写；Codex CLI 的认证文件不由本桥读取。Token 与默认绑定只保存在本机配置文件中，Token 不出现在 HTTP 响应、MCP 文本、命令行、日志或仓库里。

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
│   │   ├── client/index.js                  # dsh.client 设置面板（静态浏览器模块）
│   │   ├── locale/en.json, locale/zh.json   # DSH 插件列表本地化标题与简介
│   │   ├── assets/icon.svg                  # DSH 插件列表图标
│   │   ├── src/
│   │   │   ├── index.ts                     # Cordis 入口：加载配置、注册 effect、启动回环服务
│   │   │   ├── server.ts                    # 127.0.0.1 HTTP API + Bearer 鉴权 + 并发保护
│   │   │   ├── session-adapter.ts           # 封装官方会话枚举/创建/发送/等待完成/安全删除
│   │   │   ├── model-adapter.ts             # 读取并校验 DSH 现有模型目录（只读、脱敏）
│   │   │   ├── ui-control.ts                # 设置面板宿主侧操作（绑定、模型、安全删除，共享同一套适配器）
│   │   │   ├── remote-service.ts            # 同源 Typert Remote `dshBridge`
│   │   │   ├── binding-service.ts           # 绑定校验与持久化（HTTP 与面板共用）
│   │   │   ├── input-validation.ts / errors.ts
│   │   │   ├── workspace.ts                 # 项目路径规范化、聚合与过滤
│   │   │   ├── config.ts                    # 配置加载、Token 生成、持久化绑定、安全写入
│   │   │   └── version.ts
│   │   └── tests/                           # 客户端面板、模型、鉴权、跨域、409、等待、超时、创建/绑定、UI 删除/Token 透传、项目归一化、元数据等单元测试
│   └── antigravity-plugin-dsh-bridge/       # Antigravity 标准插件
│       ├── plugin.json                      # 官方合法顶层字段
│       ├── mcp_config.json                  # 本地 stdio MCP Server 注册
│       ├── server/mcp_server.py             # 纯 Python 标准库 MCP stdio Server（22 个工具：11 dsh_* + 11 codex_*，并发调用）
│       ├── server/codex_bridge.py           # Codex CLI 适配与独立审查状态（默认只读、自动 resume）
│       ├── server/wait_cli.py               # 后台等待 CLI（--backend dsh|codex，每段 ≤120 秒）
│       ├── skills/dsh-bridge/
│       │   ├── SKILL.md                     # 跨项目协同内核、审查与返修护栏
│       │   └── references/model-profiles.md # 九大厂商逐型号档位/缓存/审查手册
│       └── tests/                           # MCP 协议、22 工具、并发、绑定、项目过滤与 wait_cli 双后端测试
└── scripts/
    ├── install.ps1                          # Windows 一键安装（构建、备份、注册 bundle、原位热更新、迁移旧 patch）
    ├── uninstall.ps1                        # Windows 一键卸载清理
    ├── install.sh                           # macOS/Linux 一键安装（构建、备份、注册 bundle、原位文件级热更新）
    ├── uninstall.sh                         # macOS/Linux 一键卸载清理
    ├── lib/DshBridgeProfile.ps1             # Windows profile package.json / 旧 patch 的受管更新逻辑
    ├── lib/dsh-bridge-profile.mjs           # POSIX 脚本的 profile JSON / patch 受管更新逻辑
    └── tests/test-install.ps1               # Windows 安装/卸载脚本自动化测试（含原位热更新与回滚回归）
```

## 环境要求

- DeepSeek Harness 桌面版，具备 Cordis profile（desktop）。本插件的类型定义按 **DSH 0.4.0-rc.2 的 `sessionController` / `modelController` 契约，以及 `dsh.client` / Typert Remote / slots / locale 客户端接口**编写；其他版本请先按“兼容性”一节核对。
- Node.js 22+ 与 npm（仅用于构建 TypeScript 插件）。
- Python 3.10+（MCP Server 只使用标准库）。
- 可选：Codex CLI（`codex` 在 PATH 中，或用 `DSH_BRIDGE_CODEX_BIN` 指向可执行文件），用于三权分立独立红队审查；未安装/不可用时回落总指挥官亲自审查。
- Antigravity（App / CLI / IDE）支持插件目录与 `mcp_config.json`。
- Windows PowerShell 5.1+ 或 PowerShell 7+（Windows 一键脚本）；macOS/Linux 使用 `bash` 与 Node.js 22+（`install.sh` / `uninstall.sh`）。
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
6. 将构建后的 DSH 插件包（含 `lib`、`client`、`locale`、`assets`、`cordis.patch.yml`）复制到 profile 的 `node_modules`，将 Antigravity 插件目录复制到插件目录。
7. 写入失败时自动回滚本次修改；不读取、不修改任何凭据文件。

> 若使用官方 **Plugins → Add plugin**（或 `plugin_manager install_bundle`）安装了同名插件，本脚本仅在该依赖已指向当前仓库插件包（可视为重复安装）时才更新登记；非本地 spec 或指向其他位置的本地安装都会在修改文件前中止，不会被覆盖。使用本脚本安装时，不需要也不应该再往 profile 根 `cordis.patch.yml` 手写 `id: dsh-bridge` 行。

### macOS / Linux 安装（bash）

```bash
git clone <your-repository-url> dsh-bridge
cd dsh-bridge
./scripts/install.sh
```

默认安装位置为 `~/.dsh/profiles/desktop/node_modules/dsh-plugin-commander-bridge`、`~/.dsh/profiles/desktop/package.json`（只维护本插件的 `dependencies` 与 `dsh.profile.bundles`）和 `~/.gemini/config/plugins/dsh-bridge`。可用参数：

```bash
./scripts/install.sh \
  --profile-dir "$HOME/.dsh/profiles/desktop" \
  --dsh-home "$HOME/.dsh" \
  --antigravity-plugins-dir "$HOME/.gemini/config/plugins"

./scripts/install.sh --skip-build   # 跳过 npm install/build，要求 lib 已构建
```

`install.sh` 与 Windows 脚本遵循相同的安全原则：先校验 profile 与源负载，并在构建后、写入前校验目标目录归属；发现任何冲突时不会修改 profile 或插件文件。更新已存在的插件目录时原位覆盖/新增文件并删除过期旧文件，但保留目录本身（避免运行中的 `mcp_server.py` 等占用父目录导致失败），失败时原位回滚；只增量维护 `dsh.profile.bundles` 与自己的 `dependencies` 登记，不覆写非本插件托管配置，不读取、不修改任何凭据文件。改动前会备份到 `~/.dsh/backups/dsh-bridge/<timestamp>`。

### 2. 启用并验证

1. 重启 DeepSeek Harness 或重新加载 desktop profile（使 `dsh-bridge` Cordis 插件启动）。
2. 重新加载 Antigravity / 其 MCP 配置，确认插件 `dsh-bridge` 已启用。
3. 在 Antigravity 中依次调用：
   - `dsh_health` → 应返回 `{ ok: true, version, pid, uptime_sec }`；
   - `dsh_list_workspaces` → 让用户选择项目 `path`；
   - `dsh_list_sessions(workspace="<项目 path>")` → 找到指定会话 `id`（同时核对 `title` / `workspace` / `status`）；
   - `dsh_bind_session(session_id="<会话 id>", workspace="<项目 path>")` 持久化绑定；或在用户明确授权时用 `dsh_create_session(workspace="<项目 path>", title="<标题>", bind=true)` 新建并自动绑定；
   - `dsh_send_task(session_id="<会话 id>", prompt="<完整任务单>", wait=false)` → 立即返回 `turn_id`。
4. 在 DSH 桌面端打开 **插件 → 已安装 → DeepSeek Harness 协同桥 → 设置**，可直接查看桥接监听状态（地址/端口/版本，不展示 Token）、选择默认项目与会话并保存/解除绑定、在选定项目下新建命名会话，以及从 DSH 当前模型目录为会话切换模型与思考档位。面板与 `commander-bridge.json` 共用同一个持久化绑定；运行中会话不能切换模型。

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
  → 新棒异构红队：codex_list_models → codex_create_session(workspace, title,
        sandbox_mode="read-only") → codex_send_task(..., wait=false)
        → wait_cli.py --backend codex --session <codex_id> --timeout 3600
    同棒复审：留在原 Codex 会话，codex_send_task(..., wait=false) 自动 resume
  → 总指挥官结合 Codex 独立审查结论，对真实 diff / 源码 / 测试证据做 P0/P1/P2 裁决
      ├─ 通过并合入 main → 按规则安全清理已完结的 DSH 与 Codex 旧会话
      └─ 不通过 → 向 DSH 发送返修单（返修不设固定次数上限）
                    └─ 未通过则继续返修直到独立审查 PASS；仅在无进展/退化/离线/需人工输入/不可逆风险时停下汇报
```

Codex 离线或返回 `CODEX_NOT_FOUND` 时，不重试，优雅回落由总指挥官亲自审查并向人类说明。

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
- 同一绑定也可在 DSH 插件详情「设置」页保存/解除；面板只通过同源 Remote 调用宿主侧 `BridgeControl`，不读取配置文件，也不接收或渲染 Bearer Token。模型与思考档位属于 DSH 会话状态，不写入 `commander-bridge.json`。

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
| `GET /models` | `{ ok: true, models: [...] }`，仅返回 DSH 当前真实模型目录的脱敏元数据：`id`、`name`、`provider`、`provider_name`、`reasoning_efforts`、`default_reasoning_effort`、`is_default` |
| `GET /workspaces` | 聚合已有项目：`{ ok: true, workspaces: [{ path, name, session_count, running_count, last_updated_at }] }`；Windows 路径变体按规范化键去重 |
| `GET /sessions` | `{ ok: true, sessions: [{ id, title, workspace, status: "idle" \| "running", updated_at, model, model_provider, reasoning_effort, current_task_preview, token_usage?: { uncached_input_tokens, output_tokens, cache_read_tokens, cache_write_tokens } }] }`；可加 `?workspace=<项目路径>` 按规范化后的项目路径精确过滤 |
| `POST /sessions` | 入参 `{ "workspace": "<已有项目目录>", "title"?: "<自定义标题>", "model"?: "<DSH 模型 id>", "provider"?: "<提供商 id>", "reasoning_effort"?: "<思考档位 id>" }`；在指定项目中创建会话并设置标题/可选模型，返回 `{ ok: true, session_id, title, workspace, status: "idle", model, model_provider, reasoning_effort }` |
| `PUT /sessions/:id/model` | 入参 `{ "model": "<DSH 模型 id>", "provider"?: "<提供商 id>", "reasoning_effort"?: "<思考档位 id>" }`；仅空闲会话可切换，返回 `{ ok: true, session_id, model, model_provider, reasoning_effort }` |
| `GET /binding` | 读取持久化默认绑定：`{ ok: true, default_workspace, default_session_id }`（未绑定时为 `null`） |
| `PUT /binding` | 入参 `{ "session_id": "<id>" \| null, "workspace"?: "<项目路径>" }`；校验会话存在后持久化绑定，返回 `{ ok: true, default_workspace, default_session_id }`；`session_id: null` 表示显式解绑并清除项目 |
| `DELETE /sessions/:id` | 永久删除空闲且不是当前默认绑定的会话（调用 DSH 原生删除，并包含其受管子代理树）；成功返回 `{ ok: true, session_id, deleted_session_ids }`；运行中 `409 SESSION_BUSY`，当前绑定 `409 SESSION_BOUND`，不存在 `404 SESSION_NOT_FOUND`，运行时无原生删除能力 `501 SESSION_DELETE_UNSUPPORTED`，未能确认删除根会话 `500 INTERNAL_ERROR` |
| `POST /sessions/:id/send` | 入参 `{ "prompt": "...", "request_id"?: "..." }`；成功后注入会话并触发执行，返回 `{ ok: true, session_id, turn_id, status: "running" }` |
| `GET /sessions/:id/wait?timeout_sec=3600` | 阻塞等待会话回到空闲或超时；不发送任何新提示词；`timeout_sec` 默认 3600、最大 86400 |

`GET /sessions?workspace=` 与 `GET /workspaces` 使用同一套路径规范化：Windows 路径统一分隔符、去掉多余/尾随分隔符、盘符大写，比较键忽略大小写；POSIX 路径保留大小写。空 `workspace` 参数返回 `400 INVALID_REQUEST`，不存在的项目只是返回空会话列表。

会话列表中的 `model` / `model_provider` / `reasoning_effort` 优先取 DSH 会话的模型选择投影，读不到时回退到 DSH 目录默认选择，仍不可用则为 `null`；`current_task_preview` 为最近一条人类用户消息的首个非空行，空白折叠为单空格，最多 120 个 Unicode 码点（超出以 `…` 截断），没有用户消息或预览读取失败时为空字符串，且预览读取失败不会让整个列表失败。

`token_usage` 为可选只读透传字段，来源是 DSH 原生会话列表（`sessionController.list`）摘要中已提供的 `projections.values.tokenUsage`：仅当四个计数桶（`uncachedInputTokens`、`outputTokens`、`cacheReadTokens`、`cacheWriteTokens`）均为非负安全整数时，才映射为上述 snake_case 字段；原生摘要缺失、无效或被省略时该字段整体省略。桥接层绝不伪造数字，也绝不为此额外发起会话投影 RPC。上下文压力、轮次等投影默认不进入该列表摘要，因此 `GET /sessions` 不提供 `context_usage` 或 `turn_count`。

`POST /sessions` 语义：

- `workspace` 必须是已存在目录；已登记的 DSH 项目直接复用，未登记但存在的目录首次使用时注册为项目；目录不可访问返回 `404 WORKSPACE_NOT_FOUND`；
- 官方 DSH 的 `create({ cwd })` 不会把新会话挂到项目，因此桥接层先用 `workspaceRegistry.create` 取得 `workspaceId`，再调用 `sessionController.create({ workspaceId })`；标题通过 `sessionController.rename` 设置；
- 标题经 DSH 规范化后若不含可见字符，返回 `400 INVALID_TITLE`；此时新会话已经创建，响应会带 `session_created: true` 与 `session_id`，调用方应直接使用或绑定该会话，不要重复创建；
- 返回的是创建结果，不自动绑定；自动绑定由 MCP 的 `dsh_create_session(bind=true)` 调用 `PUT /binding` 完成。

`PUT /binding` 语义：

- `session_id` 非空时必须存在，否则 `404 SESSION_NOT_FOUND`；传 `workspace` 时必须与该会话所属项目一致，否则 `400 WORKSPACE_MISMATCH`；省略 `workspace` 时由桥接层推导；
- `session_id: null` 表示显式解绑（此时不允许再传 `workspace`），并把 `default_workspace` 与 `default_session_id` 都写为 `null`；
- 绑定写入与 Token/端口位于同一个 `commander-bridge.json`，使用原子替换并保留其他字段。

### 模型选择语义（v0.3.1）

- `GET /models` 只调用 DSH `modelController.catalog()`，不读取 `.credentials.yaml` 或任何 API Key；返回的元数据会丢弃模型描述、徽章与目录诊断信息，只保留模型 id/显示名、提供商 id/显示名、思考档位 id/名称/可选描述、默认档位与默认模型标记。
- 创建/切换会话时，`model` 必须出现在同一份实时 DSH 模型目录中；可选 `provider` 用于区分不同提供商的同名模型，给出时必须匹配。未知模型返回 `404 MODEL_NOT_FOUND`；同名模型跨提供商且未给 `provider` 时返回 `400 MODEL_AMBIGUOUS`；`reasoning_effort` 必须是所选模型 `reasoning_efforts` 中的 id，否则返回 `400 REASONING_EFFORT_NOT_SUPPORTED`。如果传了 `provider` 或 `reasoning_effort` 却没有 `model`，返回 `400 INVALID_REQUEST`。
- `POST /sessions` 会先校验模型再创建会话；模型无效时不会产生新会话。未传 `model` 时由 DSH 使用默认模型，响应中的模型字段可能反映当前默认选择。
- `PUT /sessions/:id/model` 只对空闲会话生效：不存在返回 `404 SESSION_NOT_FOUND`；运行中或桥接层有在途轮次返回 `409 SESSION_BUSY`；成功返回 `{ ok: true, session_id, model, model_provider, reasoning_effort }`。切换不会发送新提示词；切换前后会再次核对 DSH 状态，并用本地切换预约关闭并发竞态。
- MCP `dsh_create_session` / `dsh_set_session_model` 同样支持可选 `provider`，并透传给 HTTP；若 DSH 目录中同一模型 id 出现在多个提供商，传 `dsh_list_models` 返回的 `provider` 消歧；省略且无法自动选定唯一默认项时返回 `MODEL_AMBIGUOUS`。

### 会话删除语义（v0.3.1）

- `DELETE /sessions/:id` 只允许删除 `status === "idle"` 且不是当前默认绑定的会话。桥接层在调用前检查 DSH 运行状态、本地在途轮次/模型切换/删除预约与默认绑定，并在删除期间以本地预约阻止发送和模型切换；若调用期间会话变为运行中或成为绑定，分别返回 `409 SESSION_BUSY` / `409 SESSION_BOUND`。
- 删除使用 DSH 原生 `workspaceRegistry.deleteSession(sessionId)`，返回被删除的 session id 数组；只有返回数组包含根会话 id 时才回传成功。DSH 运行时没有该方法时映射 `501 SESSION_DELETE_UNSUPPORTED`，绝不伪造成功。
- 删除不可恢复，且会带走 DSH 管理的子代理树；调用方必须先确认会话确实无用。当前绑定受保护，不能通过先解绑再删绕过；`dsh_delete_session` 也从不隐式使用默认绑定作为目标，必须显式传 `session_id`。
- DSH 设置面板复用同一套删除能力：只有选中空闲且非当前默认绑定的会话时删除按钮可用；首次点击只展开二次确认（不发请求），确认后才调用同源 Remote 删除，取消不产生副作用；运行中或当前绑定会话禁用按钮，错误映射为可读提示，面板不接触 Token。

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

工具全集共 **22 个**：11 个 `dsh_*`（DSH 施工）与 11 个 `codex_*`（Codex 独立审查）。两者参数与校验语义对称，`dsh_*` 保持 100% 向后兼容；`codex_*` 统一经 `server/codex_bridge.py` 调用 Codex CLI，先读 `codex_health` / `codex_list_models`。

| 工具 | 参数 | 行为 |
|---|---|---|
| `dsh_health` | 无 | 检查本地 bridge 在线与鉴权是否通过。 |
| `dsh_list_models` | 无 | 返回 DSH 当前真实模型目录的脱敏元数据（模型 id/显示名、提供商、思考档位、默认项等）；只能把返回的 id 用作创建/切换参数。 |
| `dsh_list_workspaces` | 无 | 聚合已有项目（`path`、`name`、`session_count`、`running_count`、`last_updated_at`），供先选项目。 |
| `dsh_list_sessions` | `workspace`（可选） | 列出 DSH 会话（含 `model`、`model_provider`、`reasoning_effort`、最近用户任务预览 `current_task_preview` 与可选只读 `token_usage`），可按项目路径精确过滤，供用户选择与绑定。 |
| `dsh_create_session` | `workspace`（必填）、`title`（可选）、`model`（可选，来自 `dsh_list_models`）、`provider`（可选，来自 `dsh_list_models`，用于同名模型消歧）、`reasoning_effort`（可选，需匹配所选模型）、`bind`（默认 `true`） | 在指定项目内创建会话并设置标题/可选模型；`bind=true` 时自动持久化为默认绑定。仅在用户明确授权时使用。 |
| `dsh_get_binding` | 无 | 读取持久化默认绑定。 |
| `dsh_bind_session` | `session_id`（必填）、`workspace`（可选） | 校验会话存在并持久化默认绑定；省略 `workspace` 时由 bridge 推导项目。 |
| `dsh_set_session_model` | `session_id`（可选，省略则用默认绑定）、`model`（必填，来自 `dsh_list_models`）、`provider`（可选，来自 `dsh_list_models`，用于同名模型消歧）、`reasoning_effort`（可选，需匹配所选模型） | 仅对空闲会话切换模型/思考档位，不发送提示词；运行中返回 `SESSION_BUSY`，未知模型返回 `MODEL_NOT_FOUND`。 |
| `dsh_delete_session` | `session_id`（必填，绝不省略或隐式使用默认绑定） | 永久删除空闲且非当前默认绑定的会话；运行中 `SESSION_BUSY`，当前绑定 `SESSION_BOUND`，不存在 `SESSION_NOT_FOUND`，运行时无原生删除能力 `SESSION_DELETE_UNSUPPORTED`。必须先确认无用。 |
| `dsh_send_task` | `session_id`（可选，省略则用默认绑定）、`prompt`（必填）、`wait`（默认 `false`）、`timeout_sec`（默认 `120`，最大 `120`） | 发送任务并立即返回 `turn_id`；`wait=true` 也只做一次最多 120 秒的等待。 |
| `dsh_wait_session` | `session_id`（可选，省略则用默认绑定）、`timeout_sec`（默认 `120`，最大 `120`） | 只继续等待，**绝不发送新提示词**；单次 MCP 调用最多 120 秒。 |
| `codex_health` | 无 | 检查 Codex CLI 是否可用（`version` / `codex_home` / `db_readable`）；`CODEX_NOT_FOUND` 表示离线，应回落总指挥官亲自审查。 |
| `codex_list_models` | 无 | 实时读取 Codex 当前模型目录（`id`/`name`/`provider`/`reasoning_efforts`/`default_reasoning_effort`/`is_default`）；只能使用返回的 id 与思考档位。 |
| `codex_list_workspaces` | 无 | 从 Codex 本机状态聚合已有项目（`path`/`name`/`session_count`/`running_count`/`last_updated_at`）。 |
| `codex_list_sessions` | `workspace`（可选） | 列出 Codex 审查会话（`id`/`title`/`workspace`/`status`/`model`/`model_provider`/`reasoning_effort`/`sandbox_mode`/`current_task_preview`/`token_usage`），可按项目路径过滤。 |
| `codex_create_session` | `workspace`（必填）、`title`（可选；省略时默认 `Codex <项目名>`）、`model`（可选，来自 `codex_list_models`）、`provider`（可选）、`reasoning_effort`（可选，需匹配所选模型）、`sandbox_mode`（默认 `"read-only"`，可选 `"workspace-write"`/`"danger-full-access"`）、`bind`（默认 `true`） | 在指定项目创建 Codex 命名审查会话，默认只读；新棒异构红队审查先按难度选模型与思考档位。 |
| `codex_get_binding` | 无 | 读取 Codex 默认绑定（`default_workspace`/`default_session_id`）。 |
| `codex_bind_session` | `session_id`（必填）、`workspace`（可选） | 校验会话归属并持久化 Codex 默认绑定；省略 `workspace` 时由 Codex bridge 推导项目。 |
| `codex_set_session_model` | `session_id`（可选，省略用 Codex 默认绑定）、`model`（必填，来自 `codex_list_models`）、`provider`（可选）、`reasoning_effort`（可选，需匹配所选模型） | 仅对空闲 Codex 会话切换模型/思考档位；运行中 `SESSION_BUSY`，未知模型 `MODEL_NOT_FOUND`。 |
| `codex_delete_session` | `session_id`（必填，绝不省略） | 永久删除空闲且非当前默认绑定的 Codex 会话；运行中 `SESSION_BUSY`、当前绑定 `SESSION_BOUND`、不存在 `SESSION_NOT_FOUND`、CLI 不支持 `SESSION_DELETE_UNSUPPORTED`。清理旧审查会话前必须确认已完结并合入 `main`。 |
| `codex_send_task` | `session_id`（可选，省略用 Codex 默认绑定）、`prompt`（必填）、`wait`（默认 `false`）、`timeout_sec`（默认 `120`，最大 `120`） | 发送审查/复审提示词；首次以 `codex exec` 启动，后续与同棒复审自动 `codex exec resume` 复用该会话前缀缓存；`wait=false` 立即返回 `turn_id`。 |
| `codex_wait_session` | `session_id`（可选，省略用 Codex 默认绑定）、`timeout_sec`（默认 `120`，最大 `120`） | 只等待/读取当前 Codex 轮次结果，**绝不发送新提示词**；单次最多 120 秒；`timed_out` 不是失败。 |

工具返回正文是 JSON 文本。工具级失败带 `isError: true` 和 `{ "ok": false, "error": "...", "message": "..." }`；协议层参数错误（例如缺少必填参数）以 JSON-RPC error 返回。

关键结果语义：

- `timed_out: true`：轮次尚未完成，**不是失败**；应继续等待（短等待用 `dsh_wait_session`，长时间用后台 `wait_cli.py`），而不是重发任务。
- `input_required: true`：DSH 在等待桌面端审批/回答；应停下并汇报人类处理，不要绕过或重发。
- `MODEL_NOT_FOUND` / `MODEL_AMBIGUOUS` / `REASONING_EFFORT_NOT_SUPPORTED`：模型或思考档位不在 DSH 当前目录中，或同名模型跨提供商无法唯一确定。先调用 `dsh_list_models` 核对返回的 id、`provider` 与 `reasoning_efforts`；跨提供商同名时在 `dsh_create_session` / `dsh_set_session_model` 传 `provider`；不要臆造模型 ID，也不要把 MCP 的工具参数当作可自由填写的模型名。
- `SESSION_BOUND` / `SESSION_DELETE_UNSUPPORTED`：前者是当前默认绑定受保护，后者是当前 DSH 运行时没有原生删除能力；都必须如实向人类汇报，不得用解绑绕过保护，也不得伪造删除成功。`SESSION_DELETE_FAILED` 等未确认删除会映射为 `500 INTERNAL_ERROR`。
- `NO_BOUND_SESSION`：省略 `session_id` 且没有可用默认绑定时返回；先 `dsh_list_sessions` + `dsh_bind_session`，或显式传 `session_id`。
- `dsh_create_session` 创建成功但设置标题或自动绑定失败时，错误结果带 `session_created: true`、`session_id`（以及可用的 `workspace` / `title`），并提示改用 `dsh_bind_session` 完成绑定或直接使用该会话；**不要重复创建**。
- `codex_*` 的 `CODEX_NOT_FOUND`：Codex CLI 不在 PATH、`DSH_BRIDGE_CODEX_BIN` 指向不可用路径，或 Codex 离线/不可执行；**不要重试或反复探测**，应优雅回落由总指挥官亲自审查并向人类如实说明。`codex_health` 会返回 `version` / `codex_home` / `db_readable` 便于排查。
- `codex_*` 的 `WORKSPACE_NOT_FOUND` / `SESSION_NOT_FOUND` / `MODEL_NOT_FOUND` / `MODEL_AMBIGUOUS` / `REASONING_EFFORT_NOT_SUPPORTED` / `SESSION_BUSY` / `SESSION_BOUND` / `SESSION_DELETE_UNSUPPORTED`：语义与对应的 `dsh_*` 错误一致；先用 `codex_list_workspaces` → `codex_list_sessions(workspace)` → `codex_list_models` 核对真实值；删除受保护会话前必须由人类明确指示并先切换/建立新默认会话，绝不隐式解绑或伪造成功。
- `codex_wait_session` 与 `dsh_wait_session` 一样只等待、绝不发送新提示词；`codex_wait_session` 的 `timed_out: true` 不是失败，其结果不包含 `turn_id`（以 `codex_send_task` 返回值或会话记录为准）；长时间等待用 `wait_cli.py --backend codex` 分段继续。

如果 `dsh_send_task(wait=true)` 或 `codex_send_task(wait=true)` 已经成功把任务交给后端，但随后的等待请求失败，工具错误结果会附加 `send_accepted: true`、`session_id`、`turn_id`（若有），并明确提示不要重发；此时改用对应的 `dsh_wait_session` / `codex_wait_session` 或后台 `wait_cli.py`（`--backend dsh|codex`）继续等待。这条保护避免“等待失败 → 重发 → 重复施工/重复审查”。

### 三权分立异构红队闭环（v0.4.0）

- **施工权（DSH）**：总指挥官通过 `dsh_*` 工具把任务单/返修单发给 DSH 并记录 `turn_id`；DSH 在桌面端实时执行，回传真实 diff、源码与测试证据。
- **审查权（Codex）**：新棒审查开**新的 Codex 命名会话**并归位到对应项目，默认 `sandbox_mode="read-only"`（例如 `审查 M9-2 梦境与演进提案`）；先调用 `codex_list_models` 实时读取模型目录，按难度（T1/T2/T3）选择模型与思考档位，再 `codex_send_task(wait=false)` + 后台 `wait_cli.py --backend codex` 等待。**同棒复审留在原 Codex 会话**，由 `codex_bridge` 自动 `codex exec resume` 复用该会话前缀缓存，不另开会话。
- **裁决权（总指挥官）**：总指挥官结合 Codex 独立审查结论，对真实 diff / 源码 / 测试证据做 P0/P1/P2 分层裁决。审查通过并合入 `main` 后，按规则安全清理已完结且无用的 DSH 与 Codex 旧会话；Codex 删除同样受 `SESSION_BOUND` 保护，必须先切到新默认并取得人类明确指示，绝不隐式解绑或伪造删除。
- **离线回落**：若 `codex_health` 或任意 `codex_*` 返回 `CODEX_NOT_FOUND`，视为 Codex 离线/不可用，不重试，优雅回落由总指挥官亲自审查，并向人类说明回落原因；DSH 施工链路不受影响。
- 完整规则、四把手术刀与无固定上限返修（仅在无进展/退化/离线/不可逆风险时安全停机）见 SKILL.md「七、顶级审查」7.1–7.3。

### 原生后台等待 CLI

`server/wait_cli.py` 是纯 Python 标准库脚本，供 Antigravity 以原生后台任务运行，不占用 MCP 工具调用：

```text
# 施工侧（默认 --backend dsh，100% 兼容）
python "<PLUGIN_ROOT>/server/wait_cli.py" --session "<session_id>" --timeout 3600

# 审查侧（v0.4.0，Codex 独立审查会话）
python "<PLUGIN_ROOT>/server/wait_cli.py" --backend codex --session "<codex_session_id>" --timeout 3600
```

- `--backend dsh|codex`，默认 `dsh`；DSH 后端读取 `~/.dsh/commander-bridge.json`（或 `DSH_BRIDGE_CONFIG` 指向的文件），Codex 后端通过薄适配器调用 `codex_bridge.CodexBridge` 并读取 Codex home 下的 `commander-bridge.json`。两个后端都支持省略 `--session` 自动使用各自默认绑定（Codex 读取 `codex_bridge.get_binding()["default_session_id"]`）；不会把 Token 放进命令行或输出。
- DSH 后端内部按每段最多 120 秒循环调用 `GET /sessions/:id/wait`，直到完成、需要人工输入或总预算耗尽；每段不轮询。单段遇到 HTTP 层 `BRIDGE_TIMEOUT` 且总预算未耗尽时，先检查会话仍存在且状态为 `idle`/`running`，再自动续等下一段，不把单段超时误报为失败；会话消失、状态异常或预算耗尽才按错误退出。Codex 后端按 `--timeout` 总预算等待 Codex 当前轮次，**绝不发送新提示词**。
- 结束时只打印一份脱敏 JSON 摘要（附 `segments` 与 `total_elapsed_sec`）：退出码 `0` = 完成（仍需核对 `completed=true` 且 `status="idle"`）、`1` = 超时/bridge 或协议错误（含 Codex 后端超时/错误）、`2` = `input_required` 需人工审批/回答（当前由 DSH 后端产生）、`130` = 被中断；Codex 后端输出字段与退出码语义与 DSH 一致。
- 超时或错误时不要重发任务；围绕同一会话继续等待或向人类汇报；Codex 离线（`CODEX_NOT_FOUND`）则回落总指挥官亲自审查。

## 安全设计摘要

| 威胁/风险 | 设计 |
|---|---|
| 被局域网/公网访问 | 监听地址固定 `127.0.0.1`；Python 客户端也固定连接 `127.0.0.1`。 |
| 浏览器跨站调用 | 拒绝任何 `Origin` 头；不返回 CORS 允许头；校验 `Host`。 |
| 无鉴权/弱鉴权 | 首次启动生成 256-bit 随机 Token；每个请求常量时间比较 `Authorization`；长度不同也做填充比较。 |
| 凭据泄露到模型或日志 | 从不读取 `.credentials.yaml` 或 API Key；Token 不出现在 HTTP 响应、MCP 文本、stderr 或错误消息中；遥测/调试日志只记录错误类型；服务端响应里的意外 Token 会被 `[REDACTED]`。 |
| 浏览器端泄露 Token | DSH 设置面板通过同源 Typert Remote `dshBridge` 调用宿主侧操作，客户端只收到状态/模型/会话数据；不接收 Token、监听 URL 或任意 header，不调用回环 HTTP 接口，Token 不进入页面状态或 DOM。 |
| 伪造模型/读取凭据 | 模型列表只读 `modelController.catalog()` 并脱敏；`model` / `reasoning_effort` 在创建或切换前对照实时目录校验，未知或歧义即拒绝；从不读取 `.credentials.yaml` 或 API Key。 |
| 模型切换与误删撞车 | 切换/删除前检查 DSH 运行状态、桥接层在途轮次与默认绑定；运行中返回 `409 SESSION_BUSY`，当前绑定返回 `409 SESSION_BOUND`；本地切换/删除预约与 active-turn 槽位共同关闭并发竞态；无原生删除能力返回 `501 SESSION_DELETE_UNSUPPORTED`，未确认根会话被删除绝不返回成功。 |
| 代理/重定向外泄 | 纯 Python 客户端禁用环境代理（`ProxyHandler({})`）并拒绝 HTTP 重定向。 |
| 并发撞车 | 会话运行中再发送返回 `409 SESSION_BUSY`；桥接层用内存中的 active-turn 槽位防止两个调用方并发注入同一会话。 |
| 重复施工 | 等待超时只返回运行状态，不自动重发；发送成功但等待失败时带 `send_accepted` 标志，提示用 `dsh_wait_session`。 |
| 误认历史消息 | 发送前记录 DSH 游标 `baselineSeq`；等待只认该游标之后的记录/事件，避免把旧轮回复当成本轮结果。 |
| 请求过大/挂起 | 1 MiB 请求体上限；等待\<MAX 24h；客户端断开或插件卸载会中止等待并清理监听。 |
| 误覆盖用户配置 | 安装脚本先校验目标归属与登记冲突，再备份；只增改 profile `package.json` 中本插件的 `dependencies` / bundle 项，只移除旧版受管块；非本地或指向其他位置的同名安装会在改动前中止；写入失败自动回滚。卸载只移除本地 `file:` / `link:` 登记、旧版受管块和自己的插件目录；遇到非本地安装、未受管同名 `id` 或非本插件目录时保留并警告。 |

绝对红线：本仓库不含、也不得加入任何本机用户名、个人绝对路径、真实会话 ID、真实 Token 或 API 凭据。

## DeepSeek Harness Cordis API 兼容性

当前实现只依赖 Cordis 服务注入与官方 `sessionController` / `workspaceRegistry` / `modelController` 服务 API，以及 DSH 的客户端扩展接口（`dsh.client` / Typert Remote / slots / locale），不导入 DSH 私有路径，也不依赖私有包：

```ts
export const inject = ['sessionController', 'workspaceRegistry', 'modelController'];
```

运行时用能力检查确认 `sessionController` 具备 `create / rename / list / state / prompt / wait / observeState / selectModel`，`workspaceRegistry.create` 与 `modelController.catalog` 存在；删除能力 `workspaceRegistry.deleteSession` 是可选能力，存在时用于原生删除，缺失时明确映射为 `SESSION_DELETE_UNSUPPORTED`；缺少必需服务时插件不会带病启动（真实 DSH 提供这些服务，测试使用结构兼容的 fake）。使用的契约（按 DSH 0.4.0-rc.2 核实）：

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
selectModel({ sessionId, provider, model, reasoningEffort? }):
  Promise<{ selected?: { provider?, model?, reasoningEffort? } }>

// workspaceRegistry（用于把新会话挂到项目）
create(path, title?): Promise<{ id, defaultEnvironmentId?, ... }>
deleteSession?(sessionId): Promise<readonly string[]>  // 原生删除；返回被删除的 session id 数组
environments?: { mainDirectory(environmentId): string }

// modelController（DSH 现有模型目录的唯一来源）
catalog(): Promise<{
  default?: { provider, model, reasoningEffort? }
  groups: [{ id, name, models: [{
    id,
    name,
    reasoning?: { efforts: [{ id, name, description? }], defaultEffort? }
  }] }]
}>
```

其他实现要点：

- DSH `sessionController.create({ cwd })` 只创建会话，不会把会话挂到 Workspace；因此创建流程是 `workspaceRegistry.create(path)` → `sessionController.create({ workspaceId })` → 可选 `rename({ sessionId, title })`。`workspaceRegistry.create` 对已登记目录返回已有项目，对存在但未登记的目录按 DSH 规则首次登记；目录不可访问会映射为 `WORKSPACE_NOT_FOUND`。
- 插件导出的 `Config` 是原生 Schemastery `z.object({ port, configPath, defaultSessionId })` schema，DSH 配置检查器可以投影这些字段；`defaultSessionId` 只是文件未写入 `default_session_id` 时的回退值。
- 通过 `ctx.effect(...)` 注册启动逻辑并返回清理函数；卸载/禁用时中止在途等待、关闭监听、清空 active-turn 状态与模型切换预约。
- DSH 0.4.0-rc.2 的 `prompt` 只返回 `{ accepted: true }`，所以 `turn_id` 由桥接层在发送时生成/接收 `request_id` 得到，并作为 `requestId` 传给 DSH；后续 `/wait` 的结果会合并回该 `turn_id`。
- `wait` 是事件驱动阻塞，不使用 `sleep` 轮询；在“提示词刚入队但 agent 仍在维护阶段”的竞态下，桥接层要求看到本轮运行的证据（新的 assistant 记录、观察到 `running`、或基线游标之后的 `turn/end` 事件）才会报告 `completed=true`。
- `sessionController.rename` 按 DSH 规则规范化标题，规范化后为空会返回 `session/title-invalid`，桥接层映射为 `INVALID_TITLE`。
- 模型目录只用 `modelController.catalog()` 的 `groups[].models`；`BridgeModelAdapter` 按 `(provider, model)` 定位并校验 `reasoning_effort`，创建/切换最终调用 `sessionController.selectModel({ sessionId, provider, model, reasoningEffort? })`。目录元数据只保留模型/提供商/思考档位等展示字段，模型描述、徽章与目录诊断信息被丢弃；`GET /models`、`dsh_list_models` 与设置面板共用同一适配器。
- 会话删除的实际原生接口在 DSH 0.4.0-rc.2 的 `workspaceRegistry.deleteSession(sessionId)`，不在 `sessionController`；它返回被删除的 session id 数组（包含根会话，受管子代理树随之一并清理）。桥接层在本地删除预约与绑定复核之后调用它，并只在返回数组包含根会话 id 时报告成功；若运行时没有该方法返回 `501 SESSION_DELETE_UNSUPPORTED`，不伪造成功。
- DSH 设置面板通过 `package.json` 的 `dsh.client`（`platform: "web"`、`immediately: true`，并声明依赖 `dsh-api-remotes`、`dsh-client-locale`、`dsh-client-ui-plugin-manager`）与 `exports["./client"]` 加载静态模块 `client/index.js`。模块用 `window.__ModuleLoader__.load({ id, factory })` 注册，工厂内只 `require('react')`；`apply(ctx)` 中用 `ctx.slots.inject('plugins.bundle.settings', ...)` 注册插件详情设置页槽位、`ctx.locale.register('dsh-bridge', { zh, en })` 注册中英文字典，并由 `ctx.effect` 管理生命周期。
- 宿主侧 `BridgeRemoteService` 以 `@Remote` 注册 Typert Remote 命名空间 `dshBridge`（`getState`、`updateBinding`、`createSession`、`setSessionModel`）；浏览器侧只向该命名空间 `$mount` 带 strict codec 的方法描述符并调用这四个方法。面板经宿主侧 `BridgeControl` 复用 HTTP API 的同一套会话/模型/绑定适配器，不通过回环 HTTP、不接收 Token 或任意 URL/header。
- 若未来的 DSH 版本改变这些方法签名或返回结构，`session-adapter.ts` 需要同步更新；加载时的能力检查会尽早暴露不兼容。

## 测试

### TypeScript（DSH 插件）

```powershell
cd packages/dsh-plugin-commander-bridge
npm install
npm test
```

当前覆盖 **87 个**测试（`node:test`）：

- 配置：创建、幂等、端口优先级、自定义路径、非法 JSON/端口/Token、短 Token 轮换、持久化绑定读取/写入/显式解绑、`defaultSessionId` 回退与文件字段保留；
- 模型适配器：只暴露脱敏目录、丢弃模型描述/徽章/目录诊断、按 provider 消歧、未知模型/无效思考档位拒绝、目录读取失败不缓存为空列表；
- 适配器：会话枚举与当前模型/思考档位/最近用户任务预览、404/409、发送+等待本轮新回复（不误取旧回复）、超时保持锁、`input_required`、维护阶段竞态、事件 `turn/end`、中止、并发忙；在指定项目中按 `workspaceId` 创建会话并设置标题、无标题创建、目录不可访问的错误映射；创建带模型、空闲会话切换模型/档位、运行中拒绝切换、模型切换预约与并发提示互斥；删除空闲非绑定会话、运行中/缺失/绑定/原生不支持拒绝、原生错误与未确认根删除映射、删除预约与并发互斥；
- HTTP：无 Token/错 Token 401、`Origin` 与非本机 Host 403、404/409、非法超时、405/415/413/400、经 URL 编码的会话 ID、被 stop 中止的等待、Token 不回显、会话列表及模型/任务预览；`/models`、`PUT /sessions/:id/model`、带模型创建会话、非法模型在创建前拒绝、`/workspaces` 聚合与 Windows 路径去重、`/sessions?workspace=` 过滤、`POST /sessions`、`GET/PUT /binding` 校验与持久化、`WORKSPACE_MISMATCH`、`DELETE /sessions/:id` 成功/运行中/当前绑定/不存在/原生不支持；
- 客户端设置面板（`react-test-renderer` + mock DSH slots/locale/remote）：注册 strict Remote 描述符/中英文字典/设置槽位、渲染桥接状态与项目/会话/绑定、只从 DSH 目录渲染模型、新建命名会话并可选模型、空闲会话切换与忙碌禁用、远端错误本地化、Token 不进入渲染结果；
- 项目模块：Windows/POSIX 路径规范化、聚合计数与最近更新时间、按项目过滤。
- 元数据：`package.json` 的 `icon` / `locale` / `exports` / `files` / `dsh.client` 与 bundle patch 结构，并通过 Node 子路径解析服务确认 locale、icon 与 `./client` 导出可用，保证 DSH 插件列表与设置面板能加载本地化标题、简介、图标和客户端模块。

### Python（Antigravity MCP + 回环 E2E）

```powershell
cd packages/antigravity-plugin-dsh-bridge
python -m unittest discover -s tests -v
```

当前覆盖 **86 个**测试：

- 单元：配置加载、路径/环境变量、非回环 host 拒绝、端口/Token 校验、畸形 JSON 不泄露内容；初始化版本 0.4.1 协商、**22 个工具**（11 个 `dsh_*` + 11 个 `codex_*`，含对称 schema、`codex_create_session` 默认 `read-only` 与 `dsh_delete_session` 强制 `session_id`）的目录与参数约束、通知无响应、未知方法/工具错误；超时格式与 Token 脱敏；模型选择字段约束（`provider` / `reasoning_effort` 均需要 `model`）；`wait` 工具参数硬上限 120 秒（两个后端）；`CodexBridgeError` 工具错误脱敏（`CODEX_NOT_FOUND`）；`wait_cli` 分段、最终段缩短、停止条件、参数校验、`--backend dsh|codex`，以及 `BRIDGE_TIMEOUT` 的会话检查/预算耗尽早退/缺口越界；
- 端到端（子进程 MCP stdio Server + 本地 Mock Bridge）：`initialize` / `notifications/initialized` / `ping` / `tools/list`（22 个工具）、11 个 `dsh_*` 工具的成功路径、`wait=false` + `dsh_wait_session`、项目聚合与过滤、创建/绑定/默认绑定发单、创建成功但绑定失败的恢复提示、并发工具调用与 stdout 不交错、超时不是错误、`input_required`、409/404、发送后等待失败带 `send_accepted`、`dsh_list_models` 的脱敏目录、带模型创建/切换绑定会话模型/模型错误、跨提供商同名模型的 `provider` 消歧、`dsh_delete_session` 成功/忙碌/绑定/不存在/不支持与错误透传、Token 脱敏、配置/鉴权失败、JSON-RPC 错误（-32600/-32601/-32602/-32700）、批量请求、协议错误后连接仍可用、`wait_cli` 后台分段与脱敏；Codex 侧使用隔离的 `DSH_BRIDGE_CODEX_HOME` 与假 `DSH_BRIDGE_CODEX_BIN`：`codex_health`、`codex_list_models`、`codex_create_session` 默认 `sandbox_mode="read-only"` 并验证假 Codex 实际收到 `read-only` 参数、`codex_send_task(wait=false)` + `codex_wait_session`、`codex_delete_session` 与 `SESSION_BOUND` 保护、`bind`/默认标题/切换模型、缺失会话/项目/模型等工具级错误、JSON-RPC 参数错误，以及 `wait_cli.py --backend codex` 读取默认绑定并完成等待。

### Windows 安装 / 卸载脚本

先构建 DSH 插件（`npm run build`），然后运行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\tests\test-install.ps1
```

当前覆盖 **130 条断言**：本地 bundle 登记与旧 patch 迁移、重复安装幂等、非受管 patch / 非本地或指向其他位置的本地 dependency 冲突时不改任何文件、备份、包含 `client` 的负载复制、`server/codex_bridge.py` 随 `server` 目录复制并在热更新后与源文件哈希一致、`dsh.client` 与 `./client` 导出登记、`skills/dsh-bridge/references/model-profiles.md` 随 `skills` 递归复制、原位文件级热更新（目标父目录被占用时仍保留目录、覆写文件并清理过期旧文件）、热更新失败时原位回滚、卸载删除安装目录中的客户端模块并只清理自己的登记，同时保留其他插件与凭据文件、非本地安装的保留等。测试脚本默认使用 `powershell.exe`（Windows PowerShell 5.1）作为子进程，也可用 `-PowerShellExe pwsh` 指定。

POSIX 脚本可用以下命令做语法检查（需要本机有 `bash`）：

```bash
bash -n scripts/install.sh
bash -n scripts/uninstall.sh
```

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
| `SESSION_BUSY` / 409 | 目标会话已有任务在跑、桥接层有在途等待，或你正尝试为运行中的会话切换模型/删除会话。不要重发、抢切或强删；先用 `dsh_wait_session`（每次 ≤120 秒）或后台 `wait_cli.py` 等待，仍无法解决就向人类汇报。 |
| `SESSION_BOUND` / `SESSION_DELETE_UNSUPPORTED` | 前者是当前默认绑定受保护，不能删除；先确认会话确实无用并选定新默认目标，由人类明确指示改绑后再处理。后者是当前 DSH 运行时没有原生删除能力（HTTP 501）；如实汇报，绝不伪造删除成功。 |
| `SESSION_NOT_FOUND` / 404 | 用 `dsh_list_workspaces` + `dsh_list_sessions(workspace=...)` 重新核对项目、会话 ID、标题和工作区；不要猜测或擅自改发到别的会话。 |
| `WORKSPACE_NOT_FOUND` / 404 | `dsh_list_workspaces` 确认项目路径存在且可访问；创建会话的路径必须在运行 DSH 的机器上真实存在。 |
| `MODEL_NOT_FOUND` / `MODEL_AMBIGUOUS` / `REASONING_EFFORT_NOT_SUPPORTED` | 先调用 `dsh_list_models`，只使用返回的模型 id、`provider` 与 `reasoning_efforts` 中的档位 id；同名模型跨提供商时在 `dsh_create_session` / `dsh_set_session_model` 传 `provider`。不要臆造模型或注册不存在的档位。 |
| `INVALID_TITLE` / 400 | 标题经 DSH 规范化后没有可见字符；换一个包含可见字符的标题，不要用纯空白/不可见字符。若结果同时带 `session_created: true`，新会话已经存在，用其 `session_id` 继续，不要重复创建。 |
| `NO_BOUND_SESSION` | 省略 `session_id` 但没有默认绑定；先 `dsh_list_sessions` 后用 `dsh_bind_session` 绑定，或在调用中显式传 `session_id`。 |
| `dsh_create_session` 返回 `session_created: true` 且标题/绑定失败 | 新会话已经存在；用错误里的 `session_id` 调 `dsh_bind_session` 完成绑定或直接使用该会话，**不要再次创建**。 |
| 工具返回 `timed_out: true` | 任务仍在跑，不是错误。单次 `dsh_wait_session` 最多 120 秒；长时间等待用后台 `wait_cli.py` 循环分段，不要重发。 |
| 后台 `wait_cli.py` 曾出现单段 `BRIDGE_TIMEOUT` | 总预算未耗尽时会先核对会话仍存在且状态正常，再自动续等下一段；只有会话消失、状态异常或预算耗尽才以错误退出。不要因此重发任务。 |
| 工具返回 `input_required: true` | DSH 正在等待桌面端审批或回答问题；请人类处理，处理后再继续等待，不要绕过。 |
| 发送后等待报错且带 `send_accepted: true` | 任务已经被接受；记录 `turn_id`，用对应的 `dsh_wait_session` / `codex_wait_session` 或后台 `wait_cli.py`（`--backend dsh|codex`）继续等待，不要重发。 |
| `codex_health` 返回 `CODEX_NOT_FOUND` | Codex CLI 不在 PATH，或 `DSH_BRIDGE_CODEX_BIN` 指向不可用路径。不要重试或反复探测；优雅回落由总指挥官亲自审查并向人类说明。需要恢复时确认 `codex --version` 可运行后重载 MCP；不影响 `dsh_*` 工具。 |
| `codex_*` 返回 `WORKSPACE_NOT_FOUND` / `SESSION_NOT_FOUND` / `MODEL_NOT_FOUND` / `MODEL_AMBIGUOUS` / `REASONING_EFFORT_NOT_SUPPORTED` | 先用 `codex_list_workspaces` → `codex_list_sessions(workspace=...)` → `codex_list_models` 核对真实项目、会话 ID、模型 id、`provider` 与 `reasoning_efforts`；不要猜测或把不存在的模型/档位传给 `codex_create_session` / `codex_set_session_model`。 |
| `codex_delete_session` 返回 `SESSION_BOUND` / `SESSION_BUSY` / `SESSION_DELETE_UNSUPPORTED` | `SESSION_BOUND` 表示当前 Codex 默认绑定受保护：先建立/切换到新默认会话并取得人类明确指示，再删除旧会话；`SESSION_BUSY` 等待当前轮次结束；`SESSION_DELETE_UNSUPPORTED` 如实汇报，绝不伪造删除成功。 |
| `codex_wait_session` 返回 `timed_out: true` 或 `wait_cli.py --backend codex` 退出码 1 | 轮次仍在运行，不是失败；不要重发提示词。继续对同一 Codex 会话调用 `codex_wait_session` 或后台 `wait_cli.py --backend codex`；省略 `--session` 时需要 Codex 默认绑定（否则 `NO_BOUND_SESSION`）。 |
| `wait_cli.py --backend codex` 报 `NO_BOUND_SESSION` | 未传 `--session` 且 Codex 没有默认绑定；先用 `codex_list_sessions` 核对，再 `codex_bind_session` 或在命令中显式传 `--session <codex_id>`。 |
| Antigravity 中看不到 `codex_*` 工具 | 确认安装目录含 `server/codex_bridge.py`、MCP Server 已重载（工具全集应为 22 个）；`codex_*` 需要本机 Codex CLI 可用，离线时工具仍会注册但调用返回 `CODEX_NOT_FOUND`。 |
| 插件没有启动 / 工具不存在 | 检查 profile `package.json` 的 `dependencies` 是否含 `dsh-plugin-commander-bridge`、`dsh.profile.bundles` 是否含同名项；检查 `node_modules/dsh-plugin-commander-bridge` 是否含 `lib/index.js`、`client/index.js`、`cordis.patch.yml`、`locale`、`assets/icon.svg`；重启 DSH。旧版本还要确认 profile 根 `cordis.patch.yml` 没有残留的同名未受管行。查看 DSH 日志中是否有 `dsh-bridge failed to start`。 |
| DSH 插件详情里看不到「桥接设置」 | 确认安装的是 0.4.0 或更高版本（设置面板自 0.3.3 起引入），且 `package.json` 含 `dsh.client` 与 `exports["./client"]`、已安装目录含 `client/index.js`；重新运行安装脚本或重新构建并重启 DSH，等待插件重新加载。面板在插件详情「设置」页与会话顶部「桥接 / Bridge」标签页均可使用。 |
| 端口被占用 | 设置插件 `config.port` 或环境变量 `DSH_BRIDGE_PORT`，重启 DSH；确认 `commander-bridge.json` 的 `port` 和 Antigravity 端读取到的配置一致。 |
| Antigravity 中看不到 `dsh_*` 工具 | 确认插件目录在 `.gemini/config/plugins/dsh-bridge`、MCP 服务器状态为已连接、`python` 在 PATH 中、`mcp_config.json` 的 `${PLUGIN_ROOT}` 能解析到 `server/mcp_server.py`；重新加载 MCP。 |
| 出现 `[REDACTED]` | 说明服务端响应里意外出现了 Token，已被客户端脱敏。不要追问或复述该值，停止相关操作并向人类汇报。 |
| DSH 升级后插件不工作 | 对照“DeepSeek Harness Cordis API 兼容性”核对 `sessionController` / `workspaceRegistry` / `modelController` 的方法签名与返回结构，以及 `dsh.client` / Remote / slots / locale 契约；必要时更新对应适配器与 `client/index.js` 并重跑测试。 |
| `npm` / `python` 找不到 | 安装 Node.js 22+ / Python 3.10+ 并加入 PATH；已有构建产物时可使用 `install.ps1 -SkipBuild`。 |
| `index.ts` 编译失败 | 进入 `packages/dsh-plugin-commander-bridge` 执行 `npm install` 后 `npm run build`，查看 TypeScript 错误。 |

## 卸载

```powershell
# 移除本地 bundle 登记、DSH 插件包与 Antigravity 插件；默认保留桥接配置（含 Token）
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\uninstall.ps1

# 同时删除 ~/.dsh/commander-bridge.json
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\uninstall.ps1 -RemoveConfig
```

卸载脚本只删除自己安装的目录（含 `lib`、`client` 等负载）和 profile `package.json` 中的本地 `file:` / `link:` 登记与 bundle 项，并移除旧版受管块；遇到非本地 dependency 安装、未受管的同名 `id: dsh-bridge` 行或不属于本插件的目录会保留并警告，绝不会删除其他插件、其他登记或任何凭据文件。被卸载修改的 `package.json` / `cordis.patch.yml` 会先备份到 `%USERPROFILE%\.dsh\backups\dsh-bridge\uninstall-<timestamp>`。

macOS / Linux 对应命令：

```bash
./scripts/uninstall.sh
./scripts/uninstall.sh --remove-config
```

POSIX 卸载脚本同样只移除本插件的登记和确认归属的目录，默认保留 `commander-bridge.json`；`--remove-config` 才会删除该配置（含 Token）。备份写入 `~/.dsh/backups/dsh-bridge/uninstall-<timestamp>`。

## 设计边界与说明

- 本工具是**单机单用户**的本地协同桥，不是通用远程执行平台；不要把端口或配置暴露到网络。
- DSH 与 Codex 两个后端都不会擅自创建、删除或自动切换目标会话；创建仅限人类明确授权、且在选定的已有项目内进行；删除仅在确认会话无用、空闲且非当前默认绑定后执行，运行时/CLI 无原生删除能力时如实报错。发送前仍须通过各自 `*_list_workspaces` / `*_list_sessions` 核对归属。默认绑定只是单机便捷目标，用户显式指定的 `session_id` 优先，`dsh_delete_session` / `codex_delete_session` 也绝不使用隐式默认绑定。
- 模型选择只读当前真实目录（DSH 的模型目录或 `codex_list_models` 返回的 Codex 目录），不内置列表、不允许任意模型 ID；`model` / `provider` / `reasoning_effort` 在创建或切换前对照目录校验，失败不会悄悄回退。MCP `dsh_create_session` / `codex_create_session` / `dsh_set_session_model` / `codex_set_session_model` 接受可选 `provider` 解决跨提供商同名模型歧义；省略且无法用默认项唯一确定时返回 `MODEL_AMBIGUOUS`。
- DSH 设置面板只用于桥接状态、默认绑定、新建命名会话、会话模型/思考档位与安全删除空闲非绑定会话，不是通用配置编辑器；它会只读展示桥接状态并按需展示 DSH 原生返回的会话信息，不显示 Token，也不通过回环 HTTP 或浏览器存储传递 Token。
- MCP 工具调用保持轻量：`dsh_send_task` / `codex_send_task` 默认不等待，单次等待类工具最多 120 秒；长时间无人值守等待由 Antigravity 原生后台任务 `wait_cli.py --backend dsh|codex` 分段完成，后台任务结束后再唤醒总指挥官审查，不占用模型上下文轮询。`codex_wait_session` 绝不发送新提示词。
- `wait_cli.py` 的 `BRIDGE_TIMEOUT` 容错只针对 DSH 后端的 HTTP 层单段超时，且必须具备剩余总预算与会话仍存在两个条件；Codex 后端按 `--timeout` 等待 Codex 当前轮次，超时/错误同样不重发任务；它不改变完成判定。
- 完成判定以官方会话事件/游标证据为准（DSH 与 Codex 相同）：`completed=true` 且 `status=idle` 才进入审查；`timed_out`、`input_required` 与任何错误都不是完成。
- 桥接层不替代总指挥官的审查责任：施工结果必须由总指挥官基于真实 diff、源码和测试证据做最终裁决；v0.4.0 起可由只读 Codex 命名会话提供独立红队审查，Codex 离线时总指挥官亲自审查。
- 三权分立异构红队的边界：Codex 只作为独立审查者（默认 `sandbox_mode="read-only"`），不拥有施工与最终裁决权；DSH 施工、Codex 审查、总指挥官裁决三者职责分离。同棒复审必须留在原 Codex 会话以复用前缀缓存。
- `SKILL.md` 的返修不设固定次数上限；无进展死循环、会话退化、桥接离线、需人工输入和不可逆风险是安全停机条件，不能以返修次数到期为由停止或放行。

## 许可

[MIT](LICENSE)
