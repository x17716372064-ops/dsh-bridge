# dsh-plugin-commander-bridge

DeepSeek Harness 原生 Cordis 插件：在 `127.0.0.1` 上提供一个受 Bearer Token 保护的本地 HTTP 桥，让 Antigravity 能列出 DSH 项目与会话、在指定项目内创建并命名会话、持久化默认绑定、向指定会话注入任务并等待本轮完成。它是 [`dsh-bridge`](../../README.md) monorepo 的 DeepSeek Harness 端；对应的 Antigravity MCP 插件位于 `../antigravity-plugin-dsh-bridge`。

## 功能

- `GET /health`：存活与版本检查；
- `GET /workspaces`：聚合已有项目（`path`、`name`、`session_count`、`running_count`、`last_updated_at`），Windows 路径规范化去重；
- `GET /sessions`：会话列表（`id`、`title`、`workspace`、`status`、`updated_at`），可加 `?workspace=` 按项目过滤；
- `POST /sessions`：在已有项目目录内创建会话，可选设置标题；
- `GET /binding` / `PUT /binding`：读取/校验并持久化默认 `default_workspace` 与 `default_session_id`；
- `POST /sessions/:id/send`：注入 `prompt`（可选 `request_id`），并发忙返回 `409 SESSION_BUSY`；
- `GET /sessions/:id/wait?timeout_sec=3600`：事件驱动阻塞等待本轮完成，区分完成、超时与需要人工输入。

完整 REST 约定、安全设计与排查见根目录 [README](../../README.md)。

## Cordis 入口

`src/index.ts` 导出标准 Cordis 插件入口：

```ts
export const name = 'dsh-bridge';
export const inject = ['sessionController', 'workspaceRegistry'];
export { Config };

export function apply(ctx, config = {}) { /* load config; ctx.effect(...) starts/stops server */ }
```

插件只依赖官方 `sessionController` 与 `workspaceRegistry` 服务，不导入 DSH 私有模块。启动时校验服务能力（`create / rename / list / state / prompt / wait / observeState` 与 `workspaceRegistry.create`），并通过 `ctx.effect` 注册清理：停用/卸载时中止在途等待并关闭监听。`Config` 是原生 Schemastery schema，声明可选 `port`、`configPath` 与回退用 `defaultSessionId`。

当前契约按 DSH `0.4.0-rc.2` 核实。`sessionController.create({ cwd })` 不会把新会话加入项目，因此创建流程为 `workspaceRegistry.create(path)` → `sessionController.create({ workspaceId })` → 可选 `rename({ sessionId, title })`。`prompt` 只返回 `{ accepted: true }`，所以 `turn_id` 是桥接层生成/接收的 `request_id`；`wait` 使用发送前捕获的游标基线，避免把旧轮回复误判为完成。

## 构建与测试

```powershell
npm install
npm run build   # 输出到 lib/
npm test        # tsc + node:test，51 个测试（含项目聚合、创建/绑定、插件元数据与导出解析校验）
```

`cordis.patch.yml` 使本包可作为 DSH bundle 被加载；行 id 为 `dsh-bridge`。`locale/en.json`、`locale/zh.json` 与 `assets/icon.svg` 通过 `package.json` 的 `exports` / `files` / `icon` 暴露，供 DSH 插件列表显示本地化标题、简介和图标。若用本仓库的 `scripts/install.ps1` 安装，脚本会把本包复制到 desktop profile 的 `node_modules`，并在 profile 的 `package.json` 中把本包登记为本地 `file:` 依赖且加入 `dsh.profile.bundles`；profile 根 `cordis.patch.yml` 只用于清理旧版受管块，不再新增 `dsh-bridge` 行。

## 配置

- 默认配置路径 `~/.dsh/commander-bridge.json`（可用插件 `config.configPath` 或环境变量 `DSH_BRIDGE_CONFIG` 覆盖读取端路径）。
- 端口优先级：`config.port` > `DSH_BRIDGE_PORT` > 已有文件 `port` > `17890`。
- 持久化绑定 `default_workspace` / `default_session_id` 与 Token 位于同一配置文件；`config.defaultSessionId` 仅在文件从未写入 `default_session_id` 时作为回退，显式 `null` 可抑制回退。
- 首次启动生成 256-bit 随机 Token（64 位 hex）；文件不存在时自动创建。畸形 JSON 不会被覆盖。
- 仅监听 `127.0.0.1`；拒绝带 `Origin` 的请求与非本机 `Host`；Authorization 使用常量时间比较；Token 不写入日志、响应或错误消息。
- 插件不读取、不修改 DSH 的 `.credentials.yaml` 或任何模型 API 凭据。

## 安全边界

这是单机本地桥，仅供 Antigravity 与 DeepSeek Harness 在本机协同。不要把监听端口暴露到网络，不要把 `commander-bridge.json` 提交到仓库或粘贴到对话中。轮换 Token 时先停止 DSH，再修改/删除配置中的 `token` 并重启。

## 许可

MIT。
