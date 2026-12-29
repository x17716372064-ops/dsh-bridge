# dsh-plugin-commander-bridge

DeepSeek Harness 原生 Cordis 插件：在 `127.0.0.1` 上提供一个受 Bearer Token 保护的本地 HTTP 桥，并在 DSH「插件 → 已安装 → DeepSeek Harness 协同桥 → 设置」中渲染可视化配置面板。它让 Antigravity 能列出 DSH 项目与会话、创建并命名会话、持久化默认绑定、读取真实模型目录、为会话切换模型与思考档位、注入任务并等待本轮完成，以及安全清理空闲且非默认绑定的旧会话。它是 [`dsh-bridge`](../../README.md) monorepo 的 DeepSeek Harness 端；对应的 Antigravity MCP 插件位于 `../antigravity-plugin-dsh-bridge`。

## 功能

- `GET /health`：存活与版本检查；
- `GET /workspaces`：聚合已有项目（`path`、`name`、`session_count`、`running_count`、`last_updated_at`），Windows 路径规范化去重；
- `GET /models`：只返回 DSH 当前真实模型目录的脱敏元数据（模型 id/显示名、提供商标识与名称、思考档位、默认项），不含模型描述、徽章、目录诊断或任何凭据；
- `GET /sessions`：会话列表（`id`、`title`、`workspace`、`status`、`updated_at`、`model`、`model_provider`、`reasoning_effort`、`current_task_preview`），可加 `?workspace=` 按项目过滤；
- `POST /sessions`：在已有项目目录内创建会话，可选设置标题、`model`、`provider` 与 `reasoning_effort`；模型与提供商必须来自当前目录；
- `PUT /sessions/:id/model`：在会话空闲时切换模型与可选思考档位；运行中返回 `409 SESSION_BUSY`，未知模型返回 `404 MODEL_NOT_FOUND`，会话不存在返回 `404 SESSION_NOT_FOUND`；
- `DELETE /sessions/:id`：仅删除空闲且非当前默认绑定的会话；运行中返回 `409 SESSION_BUSY`，当前绑定返回 `409 SESSION_BOUND`，不存在返回 `404 SESSION_NOT_FOUND`，运行时没有原生删除能力返回 `501 SESSION_DELETE_UNSUPPORTED`；删除前在服务端再次核对绑定，原生结果未确认包含根会话则报错，绝不伪造成功；
- `GET /binding` / `PUT /binding`：读取/校验并持久化默认 `default_workspace` 与 `default_session_id`；
- `POST /sessions/:id/send`：注入 `prompt`（可选 `request_id`），并发忙返回 `409 SESSION_BUSY`；
- `GET /sessions/:id/wait?timeout_sec=3600`：事件驱动阻塞等待本轮完成，区分完成、超时与需要人工输入。

完整 REST 约定、安全设计与排查见根目录 [README](../../README.md)。

## DSH 设置面板

`package.json` 通过 `dsh.client` 声明浏览器端扩展（`platform: "web"`、`immediately: true`，依赖 `@deepseek-ai/dsh-api-remotes`、`@deepseek-ai/dsh-client-locale`、`@deepseek-ai/dsh-client-ui-plugin-manager`），并通过 `exports["./client"]` 暴露静态入口 `client/index.js`。入口不经过项目构建：

- 以 `window.__ModuleLoader__.load({ id: 'dsh-plugin-commander-bridge', factory })` 注册模块，工厂内只 `require('react')`；
- `apply(ctx)` 中用 `ctx.slots.inject('plugins.bundle.settings', ...)` 注册仅在本插件详情设置页显示的槽位，用 `ctx.locale.register('dsh-bridge', { zh, en })` 注册中英文字典，并由 `ctx.effect` 管理生命周期；
- 宿主侧 `src/remote-service.ts` 以 Typert `@Remote` 注册命名空间 `dshBridge` 的 `getState`、`updateBinding`、`createSession`、`setSessionModel`；浏览器只调用这四个同源插件方法，面板不连接回环 HTTP，也不接收 Token、任意 URL 或 header；
- 面板展示监听端口、版本与运行状态（永不显示 Token），下拉选择默认项目与默认绑定会话，在选定项目下新建命名会话，并且只能从 DSH 现有模型下拉列表中选择会话模型与思考档位。绑定与 `commander-bridge.json` 双向一致，修改后刷新页面仍保持。

## Cordis 入口

`src/index.ts` 导出标准 Cordis 插件入口：

```ts
export const name = 'dsh-bridge';
export const inject = ['sessionController', 'workspaceRegistry', 'modelController'];
export { Config };

export function apply(ctx, config = {}) { /* load config; ctx.effect(...) starts/stops server and registers the Remote service */ }
```

插件只依赖官方 `sessionController`、`workspaceRegistry`、`modelController` 服务，不导入 DSH 私有模块。启动时校验必需服务能力（`create / rename / list / state / prompt / wait / observeState / selectModel`、`workspaceRegistry.create` 与 `modelController.catalog`）；`workspaceRegistry.deleteSession` 是可选能力，存在时用于原生删除，缺失时 `DELETE` 明确返回 `501 SESSION_DELETE_UNSUPPORTED`。插件通过 `ctx.effect` 注册清理：停用/卸载时中止在途等待、关闭监听并释放模型切换/删除预约。`Config` 是原生 Schemastery schema，声明可选 `port`、`configPath` 与回退用 `defaultSessionId`。

当前契约按 DSH `0.4.0-rc.2` 核实。`sessionController.create({ cwd })` 不会把新会话加入项目，因此创建流程为 `workspaceRegistry.create(path)` → `sessionController.create({ workspaceId })` → 可选 `rename({ sessionId, title })`。`prompt` 只返回 `{ accepted: true }`，所以 `turn_id` 是桥接层生成/接收的 `request_id`；`wait` 使用发送前捕获的游标基线，避免把旧轮回复误判为完成。模型目录只来自 `modelController.catalog().groups[].models`，切换与创建时带模型最终调用 `sessionController.selectModel({ sessionId, provider, model, reasoningEffort? })`；不内置模型列表，不接受目录外模型。原生删除接口是 `workspaceRegistry.deleteSession(sessionId)`（不在 `sessionController`），返回被删除的 session id 数组（含根会话）；桥接层只在结果包含根会话时报告成功。

## 模块结构

| 路径 | 职责 |
|---|---|
| `src/index.ts` | Cordis 入口、服务能力校验、HTTP 与 Remote 服务生命周期 |
| `src/server.ts` | 127.0.0.1 HTTP API、Bearer 常量时间校验、Origin/Host 防护、请求校验 |
| `src/session-adapter.ts` | 会话枚举、创建、发送、等待、安全删除与本轮回答提取；模型选择与并发预约 |
| `src/model-adapter.ts` | 唯一模型目录适配器：脱敏、定位、思考档位校验；不读取凭据 |
| `src/workspace.ts` | 项目路径规范化、聚合与过滤 |
| `src/binding-service.ts` | 校验并持久化默认绑定，工作区由真实会话推导 |
| `src/input-validation.ts` / `src/errors.ts` | 请求体字段校验与桥接层错误类型 |
| `src/ui-control.ts` | 设置面板的宿主侧操作，复用 HTTP API 同一套适配器 |
| `src/remote-service.ts` | Typert `@Remote` 命名空间 `dshBridge`，仅供 DSH 前端调用 |
| `src/config.ts` | 配置加载、Token 生成、持久化绑定、安全写入 |
| `client/index.js` | DSH 设置面板静态客户端（React、原生 slots/locale/Remote） |

## 构建与测试

```powershell
npm install
npm run build   # 输出到 lib/
npm test        # tsc + node:test，80 个测试（含模型目录、会话模型切换、删除/绑定保护、设置面板、插件元数据与导出解析校验）
```

`cordis.patch.yml` 使本包可作为 DSH bundle 被加载；行 id 为 `dsh-bridge`。`locale/en.json`、`locale/zh.json` 与 `assets/icon.svg` 通过 `package.json` 的 `exports` / `files` / `icon` 暴露，供 DSH 插件列表显示本地化标题、简介和图标；`client/index.js` 通过 `exports["./client"]` 与 `dsh.client` 暴露，供 DSH 设置页加载。若用本仓库的 `scripts/install.ps1` 安装，脚本会把本包（含 `lib`、`client`、`locale`、`assets`、`cordis.patch.yml`）复制到 desktop profile 的 `node_modules`，并在 profile 的 `package.json` 中把本包登记为本地 `file:` 依赖且加入 `dsh.profile.bundles`；profile 根 `cordis.patch.yml` 只用于清理旧版受管块，不再新增 `dsh-bridge` 行。

## 配置

- 默认配置路径 `~/.dsh/commander-bridge.json`（可用插件 `config.configPath` 或环境变量 `DSH_BRIDGE_CONFIG` 覆盖读取端路径）。
- 端口优先级：`config.port` > `DSH_BRIDGE_PORT` > 已有文件 `port` > `17890`。
- 持久化绑定 `default_workspace` / `default_session_id` 与 Token 位于同一配置文件；`config.defaultSessionId` 仅在文件从未写入 `default_session_id` 时作为回退，显式 `null` 可抑制回退。HTTP API 与 DSH 设置面板都通过同一份 `BindingStore` 写入。
- 首次启动生成 256-bit 随机 Token（64 位 hex）；文件不存在时自动创建。畸形 JSON 不会被覆盖。
- 仅监听 `127.0.0.1`；拒绝带 `Origin` 的请求与非本机 `Host`；Authorization 使用常量时间比较；Token 不写入日志、响应、错误消息、MCP 文本或 DSH 前端页面状态。
- 插件不读取、不修改 DSH 的 `.credentials.yaml` 或任何模型 API 凭据；模型目录只读 `modelController.catalog()`，仅返回脱敏元数据。

## 安全边界

这是单机本地桥，仅供 Antigravity 与 DeepSeek Harness 在本机协同。不要把监听端口暴露到网络，不要把 `commander-bridge.json` 提交到仓库或粘贴到对话中。轮换 Token 时先停止 DSH，再修改/删除配置中的 `token` 并重启。设置面板与宿主侧 Remote 服务不接收浏览器的任意 URL、请求头或 Token；对运行中会话的模型切换返回 `409 SESSION_BUSY`，模型不存在、同名模型无法消歧或思考档位不被支持时会明确拒绝，不会回退到其他模型。删除接口拒绝运行中、当前默认绑定与不存在的会话；缺少原生删除能力或无法确认根会话被删除时明确报错，不会报告成功。

## 许可

MIT。
