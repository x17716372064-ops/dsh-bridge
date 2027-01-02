# antigravity-plugin-dsh-bridge

Antigravity 标准插件（manifest 名称 `dsh-bridge`）：通过本地 stdio MCP Server 按项目选择/创建/绑定 DeepSeek Harness 会话、读取 DSH 现有模型目录、为会话选择模型与思考档位（支持跨提供商 `provider` 消歧）、把任务发给指定会话、安全清理空闲且非默认绑定的旧会话，并由原生后台等待任务在完成后唤醒审查。它是 [`dsh-bridge`](../../README.md) monorepo 的 Antigravity 端；DeepSeek Harness 端位于 `../dsh-plugin-commander-bridge`。

## 内容

| 路径 | 用途 |
|---|---|
| `plugin.json` | 插件清单，仅使用官方基础字段（name / displayName / version / description / suggestedPrompts） |
| `mcp_config.json` | 注册本地 stdio MCP Server，命令为 `python ${PLUGIN_ROOT}/server/mcp_server.py` |
| `server/mcp_server.py` | 纯 Python 标准库 MCP Server（零第三方依赖，工具调用并发执行，stdout 写入加锁） |
| `server/wait_cli.py` | 纯 Python 标准库后台等待 CLI：按 ≤120 秒分段循环等待，单段 `BRIDGE_TIMEOUT` 会在总预算内核对会话后自动续等，直到完成/人工输入/总预算耗尽，只输出脱敏 JSON 摘要 |
| `skills/dsh-bridge/SKILL.md` | 协同工作流、红队审查与无固定上限返修（安全停机条件见 7.3） |
| `rules/dsh-bridge-commander.md` | 总指挥官常驻规则（YAML 含 `trigger: always_on`，≤60 行）：触发即读 SKILL、三权分立、≤400 行拆棒硬门禁、`idle` 才发/切/删、不伪造完成与 Token 红线 |
| `skills/dsh-bridge/references/model-profiles.md` | 按需读取的九大厂商模型档案：逐型号推理档位、T1/T2/T3 任务选档、缓存防击穿与审查加成 |
| `skills/dsh-bridge/references/task-and-code-quality.md` | 按需读取的任务与代码质量手册：拆棒决策表与三段拆法、发单前三项必填契约、反 AI 测试剧场清单、深模块标尺与长会话退化交接模板 |
| `skills/dsh-bridge/references/repo-hygiene.md` | 按需读取的目录整洁规范：目录分层、`AGENTS.md`/`.editorconfig`/`.gitattributes`/`.gitignore` 模板、临时文件零污染与单一事实源检查清单 |
| `tests/` | 单元测试、基于本地 Mock Bridge 的 MCP 端到端测试、`wait_cli` 分段/超时容错测试与插件规则自检（`test_plugin_rules.py`：常驻规则行数/触发条件、手册引用不断链、凭据不回显） |

## MCP 工具

- `dsh_health`：检查 bridge 在线与鉴权；
- `dsh_list_workspaces`：聚合已有项目（路径规范化去重）；
- `dsh_list_sessions(workspace?)`：列出 DSH 会话，可按项目过滤；返回当前模型、推理档位与最近用户任务预览；
- `dsh_list_models`：读取 DSH 当前真实可用模型目录的脱敏元数据（模型 id/显示名、提供商标识与名称、思考档位列表与默认项）；只读、不读取凭据；
- `dsh_create_session(workspace, title?, bind=True, model?, provider?, reasoning_effort?)`：在指定已有项目内创建会话并设置标题；可从不含目录外模型的现有目录中选模型、可选 `provider` 与思考档位，默认绑定（仅在人类明确授权时使用）；
- `dsh_set_session_model(session_id?, model, provider?, reasoning_effort?)`：为默认绑定的空闲会话或指定空闲会话切换模型、可选 `provider` 与思考档位，绝不发送任务；运行中返回 `SESSION_BUSY`，模型不存在、同名模型无法消歧或档位不支持时明确报错；
- `dsh_delete_session(session_id)`：永久删除指定的空闲且非当前默认绑定会话（使用 DSH 原生 `workspaceRegistry.deleteSession`，受管子代理树随 DSH 语义清理）；`session_id` 必填且绝不使用默认绑定。运行中返回 `SESSION_BUSY`、当前绑定返回 `SESSION_BOUND`、不存在返回 `SESSION_NOT_FOUND`、运行时无原生删除能力返回 `SESSION_DELETE_UNSUPPORTED`；删除不可撤销，调用前必须确认会话已无用；
- `dsh_get_binding` / `dsh_bind_session(session_id, workspace?)`：读取/持久化默认绑定；
- `dsh_send_task(prompt, session_id?, wait=False, timeout_sec=120)`：发送任务；省略 `session_id` 用默认绑定，默认立即返回 `turn_id`，`wait=True` 也只等待一次（最多 120 秒）；
- `dsh_wait_session(session_id?, timeout_sec=120)`：只继续等待，绝不发送提示词，单次最多 120 秒。

工具返回 JSON 文本。`timed_out: true` 不是错误，应继续等待而不是重发；`input_required: true` 表示 DSH 在等待人工审批，应停下汇报。若发送成功但等待失败，错误结果会带 `send_accepted: true` 与 `turn_id`，提示不要重发；若 `dsh_create_session` 创建成功但设置标题、切换模型或绑定失败，会带 `session_created: true` 与 `session_id`，提示改用 `dsh_set_session_model` / `dsh_bind_session` 或直接使用该会话，不要重复创建。模型相关错误（`MODEL_NOT_FOUND` / `MODEL_AMBIGUOUS` / `REASONING_EFFORT_NOT_SUPPORTED`）应先重新调用 `dsh_list_models`；同名模型跨提供商时在 `dsh_create_session` / `dsh_set_session_model` 传返回的 `provider`（`provider` 与 `reasoning_effort` 都需要 `model`）。`dsh_delete_session` 的服务端错误（`SESSION_BUSY` / `SESSION_BOUND` / `SESSION_NOT_FOUND` / `SESSION_DELETE_UNSUPPORTED` 等）原样透传，不复述 Token。

## 原生后台等待

MCP 工具调用不能长时间阻塞，因此 Antigravity 应以原生后台任务运行：

```text
python "<PLUGIN_ROOT>/server/wait_cli.py" --session "<session_id>" --timeout 3600
```

`--session` 省略时使用默认绑定；`--timeout` 是总预算（默认 3600 秒，最大 86400 秒）。脚本内部每段最多 120 秒调用一次 bridge `/wait`，直到完成、需要人工输入或总预算耗尽；单段 `/wait` 返回 `BRIDGE_TIMEOUT` 且总预算未耗尽时，先核对会话仍存在且状态正常，再自动续等下一段，不会第一次单段超时就直接失败退出。结束时 stdout 只输出一份脱敏 JSON 摘要。退出码：`0` 完成、`1` 超时/错误、`2` 需要人工审批/回答、`130` 被中断。后台任务结束会唤醒 Antigravity 继续审查；超时后不要重发任务。

## 配置

MCP Server 与 `wait_cli.py` 自动读取 `~/.dsh/commander-bridge.json`，或用环境变量 `DSH_BRIDGE_CONFIG` 指定路径。配置文件由 DeepSeek Harness 端插件生成，包含 `host`（仅 `127.0.0.1` / `localhost`）、`port`、`token`，绑定后还会包含 `default_workspace` 与 `default_session_id`。Token 只发给本机回环地址，绝不回显到模型；意外出现在 bridge 响应中的 Token 会被替换为 `[REDACTED]`。DSH 端的可视化设置面板通过原生插件 Remote 通道读写同一份绑定，不把 Token 暴露到浏览器。

需要 Python 3.10+，且 `python` 在 Antigravity 的 PATH 中。

## 协议与安全

- 实现 JSON-RPC 2.0（换行分隔 stdio）：`initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`；参数/方法错误按 JSON-RPC error 返回；
- 固定连接 `127.0.0.1`，禁用系统代理与 HTTP 重定向；
- 每个请求携带 `Authorization: Bearer <token>`；MCP 进程不读取 DSH 的 `.credentials.yaml` 或任何 API 密钥；
- 模型目录仅来自 DSH 的真实目录并通过 `GET /models` 读取，不硬编码模型，不在本地推断或伪造模型 ID；
- 不向模型输出 Token、配置文件内容或上游错误体。

## 测试与校验

```powershell
python -m unittest discover -s tests -v   # 含模型工具、provider 消歧、会话安全删除、子进程 MCP 端到端回环、并发、wait_cli 分段/超时容错与插件规则自检
agy plugin validate .                      # 可选：清单校验
```

详细安装、REST 契约、Cordis API 兼容性与排查见根目录 [README](../../README.md)。

## 许可

MIT。
