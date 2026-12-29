# antigravity-plugin-dsh-bridge

Antigravity 标准插件（manifest 名称 `dsh-bridge`）：通过本地 stdio MCP Server 把任务发给 DeepSeek Harness 会话并等待完成。它是 [`dsh-bridge`](../../README.md) monorepo 的 Antigravity 端；DeepSeek Harness 端位于 `../dsh-plugin-commander-bridge`。

## 内容

| 路径 | 用途 |
|---|---|
| `plugin.json` | 插件清单，仅使用官方基础字段（name / displayName / version / description / suggestedPrompts） |
| `mcp_config.json` | 注册本地 stdio MCP Server，命令为 `python ${PLUGIN_ROOT}/server/mcp_server.py` |
| `server/mcp_server.py` | 纯 Python 标准库 MCP Server（零第三方依赖） |
| `skills/dsh-bridge/SKILL.md` | 协同工作流、红队审查与自动返修上限（2 次） |
| `tests/` | 单元测试与基于本地 Mock Bridge 的 MCP 端到端测试 |

## MCP 工具

- `dsh_health`：检查 bridge 在线与鉴权；
- `dsh_list_sessions`：列出 DSH 会话供选择绑定；
- `dsh_send_task(session_id, prompt, wait=True, timeout_sec=3600)`：发送任务，`wait=True` 时阻塞等待本轮完成并返回最终摘要；
- `dsh_wait_session(session_id, timeout_sec=3600)`：只继续等待，绝不发送提示词。

工具返回 JSON 文本。`timed_out: true` 不是错误，应使用 `dsh_wait_session` 继续等待而不是重发；`input_required: true` 表示 DSH 在等待人工审批，应停下汇报。若发送成功但等待失败，错误结果会带 `send_accepted: true` 与 `turn_id`，提示不要重发。

## 配置

MCP Server 自动读取 `~/.dsh/commander-bridge.json`，或用环境变量 `DSH_BRIDGE_CONFIG` 指定路径。配置文件由 DeepSeek Harness 端插件生成，包含 `host`（仅 `127.0.0.1` / `localhost`）、`port`、`token`。Token 只发给本机回环地址，绝不回显到模型；意外出现在 bridge 响应中的 Token 会被替换为 `[REDACTED]`。

需要 Python 3.10+，且 `python` 在 Antigravity 的 PATH 中。

## 协议与安全

- 实现 JSON-RPC 2.0（换行分隔 stdio）：`initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`；参数/方法错误按 JSON-RPC error 返回；
- 固定连接 `127.0.0.1`，禁用系统代理与 HTTP 重定向；
- 每个请求携带 `Authorization: Bearer <token>`；MCP 进程不读取 DSH 的 `.credentials.yaml` 或任何 API 密钥；
- 不向模型输出 Token、配置文件内容或上游错误体。

## 测试与校验

```powershell
python -m unittest discover -s tests -v   # 27 个测试（含子进程 MCP 端到端回环）
agy plugin validate .                      # 可选：清单校验
```

详细安装、REST 契约、Cordis API 兼容性与排查见根目录 [README](../../README.md)。

## 许可

MIT。
