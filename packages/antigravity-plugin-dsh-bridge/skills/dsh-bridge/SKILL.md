---
name: dsh-bridge
description: 通过本地回环桥接选择 DeepSeek Harness 项目与会话、读取 DSH 现有模型并为空闲会话选择模型/思考档位、创建或绑定会话、发送任务单，并用原生后台等待任务在完成后唤醒；用于 Antigravity 总指挥官与 DSH 施工执行者之间的无人值守协同、红队审查、有限返修与下一棒推进。
---

# DeepSeek Harness 协同工作流（dsh-bridge）

你是 **Antigravity 总指挥官 / 审查者**；DeepSeek Harness（DSH）会话是**施工执行者**。双方通过本地回环 bridge 通信，只有 Antigravity 发起调用，DSH 在桌面界面中实时执行。你不需要也不允许接触 bridge Token。

## 绝对红线

1. **只走本地 bridge**：只使用本技能的 `dsh_*` 工具和插件自带的 `server/wait_cli.py`；不访问外部网络，不读取 `~/.dsh/.credentials.yaml` 或任何 API 密钥，不索要、不打印、不写入 Token。
2. **先选项目与会话，再发单**：先调用 `dsh_list_workspaces` 让人类选择项目，再用 `dsh_list_sessions(workspace=...)` 核对目标 `session_id`、标题和工作区；已有绑定可用 `dsh_get_binding` 复核。用户指定会话不存在或身份不符时，停下向人类确认；**绝不擅自改发到另一个会话**。只有人类明确要求时才调用 `dsh_create_session` 新建会话。
3. **模型只选 DSH 现有目录**：用 `dsh_list_models` 读取 DSH 当前真实可用的模型与思考档位，只把返回的模型 id / 档位 id 传给 `dsh_create_session` 或 `dsh_set_session_model`；绝不硬编码、猜测或拼接不存在的模型，不读取任何凭据文件，也不在 MCP 中传 `provider`。切换模型只用于空闲会话；运行中先等待，不强行切换。遇到 `MODEL_NOT_FOUND` / `MODEL_AMBIGUOUS` / `REASONING_EFFORT_NOT_SUPPORTED` 时重新读取模型目录；跨提供商同名模型无法消歧时请人类在 DSH 设置面板选择，不擅自替代。
4. **不撞车、有优先级**：发单前确认目标会话 `status === "idle"`。若 `SESSION_BUSY` 或会话正在运行，不要重复发送、并发塞任务或强行切换模型；先等待（见下文后台等待）。同一会话的返修单优先于排队中的新任务。
5. **不伪造完成**：只有 `completed === true` 且 `status === "idle"` 才表示施工轮次结束。`timed_out === true`、`input_required === true` 或任何 `isError: true` 都不是完成；后台等待退出码为 0 也必须再核对 JSON 中的这两个字段。
6. **必须红队审查**：每次收到完成结果后，先审查真实产物、真实 diff 与测试证据，再决定放行或返修；不得只看“自验全绿”摘要放行。

## 工具

MCP 工具（返回正文为 JSON 文本）：

| 工具 | 用途 |
|---|---|
| `dsh_health` | 检查本地 bridge 是否在线、鉴权是否通过及版本。 |
| `dsh_list_workspaces` | 列出已有 DSH 项目：`path`、`name`、`session_count`、`running_count`、`last_updated_at`。 |
| `dsh_list_sessions(workspace?)` | 列出 DSH 会话（`id`、`title`、`workspace`、`status`、`updated_at`、`model`、`model_provider`、`reasoning_effort`、`current_task_preview`），可按项目精确过滤。 |
| `dsh_list_models` | 读取 DSH 当前真实模型目录的脱敏元数据（模型 id/显示名、提供商、思考档位及默认项）；只读、不读取凭据。 |
| `dsh_create_session(workspace, title?, bind=True, model?, reasoning_effort?)` | 在已有项目目录内新建会话，可设置标题；可选从 DSH 现有目录中指定模型与思考档位（档位必须随模型提供）；默认把新会话持久化为默认绑定。仅在人类明确要求时使用。 |
| `dsh_set_session_model(session_id?, model, reasoning_effort?)` | 为默认绑定的空闲会话或指定空闲会话切换模型与思考档位；绝不发送任务，绝不切换运行中会话。 |
| `dsh_get_binding` | 读取默认绑定：`default_workspace`、`default_session_id`；`null` 表示未绑定。 |
| `dsh_bind_session(session_id, workspace?)` | 人工绑定默认会话并持久化；省略 `workspace` 时由 bridge 校验会话并自动推导项目。 |
| `dsh_send_task(session_id?, prompt, wait=False, timeout_sec=120)` | 向指定会话（省略则用默认绑定）发送任务。默认 `wait=False` 立即返回 `turn_id`；`wait=True` 也最多等待 120 秒。 |
| `dsh_wait_session(session_id?, timeout_sec=120)` | 只继续等待（省略 `session_id` 则用默认绑定），**绝不发送任何新提示词**。单次调用最多 120 秒。 |

长等待由 Antigravity **原生后台任务**运行本插件目录下的 `server/wait_cli.py` 完成（下文记为 `<PLUGIN_ROOT>/server/wait_cli.py`）。它不属于 MCP 工具，但读取同一份本地配置，不会向模型输出 Token。

## 工具返回语义

- 工具级失败带 `isError: true` 与 `{"ok": false, "error": "...", "message": "..."}`；协议层参数错误（如缺少必填参数）是 JSON-RPC 错误。
- `SESSION_BUSY`：目标会话正在运行、已有在途轮次，或你正尝试切换运行中会话的模型；**不要重发或抢切**，先等待。
- `SESSION_NOT_FOUND` / `WORKSPACE_NOT_FOUND`：回到项目/会话列表重新核对，不得猜测替代。
- `MODEL_NOT_FOUND` / `MODEL_AMBIGUOUS` / `REASONING_EFFORT_NOT_SUPPORTED`：重新调用 `dsh_list_models`，只使用真实返回的模型与档位 id；同名模型跨提供商无法在 MCP 中消歧时，请人类在 DSH 设置面板或 HTTP API 用 `provider` 选择，不擅自替代。
- `timed_out: true`：任务仍在跑，**不是失败**；继续等待，绝不能重发。`dsh_wait_session` 本身最多 120 秒，所以它经常返回超时是正常的；更长等待用后台 `wait_cli.py`。
- `input_required: true`：DSH 在等待桌面端审批/回答；停下并汇报人类处理，不要绕过或重发。
- `send_accepted: true`：任务已成功投递但随后等待失败；立即记录 `turn_id`，改用 `dsh_wait_session` 或后台 `wait_cli.py` 继续等待，**不得重发**。
- `dsh_create_session` 创建成功但设置标题、切换模型或绑定失败时会带 `session_created: true`、`session_id` 和恢复提示；**不要重复创建**，改用 `dsh_set_session_model` / `dsh_bind_session` 收尾或直接使用该会话。

## 原生后台等待

发送任务拿到 `turn_id` 后，在 Antigravity 中以原生后台任务运行（使用本技能所在插件的真实路径替换 `<PLUGIN_ROOT>`）：

```text
python "<PLUGIN_ROOT>/server/wait_cli.py" --session "<session_id>" --timeout 3600
```

- 不传 `--session` 时使用已持久化的默认绑定；为防串会话，通常应显式传入刚发送任务的 `session_id`。
- `--timeout` 是总预算（默认 3600 秒，最大 86400 秒）；CLI 内部每段最多 120 秒调用一次 bridge `/wait`，直到完成、需要人工输入或总预算耗尽。它在后台运行，不占住 MCP 工具调用。
- 单段 `/wait` 偶发 `BRIDGE_TIMEOUT` 且总预算未耗尽时，CLI 会先检查会话仍存在且状态正常，再自动续等下一段，不会第一次单段超时就误报失败；只有会话消失、状态异常或总预算耗尽才以错误退出。此容错不改变完成判定，也不代表可以重发任务。
- 正常结束时 stdout 只打印一份脱敏 JSON 摘要（包含 `segments`、`total_elapsed_sec`）。后台任务结束会自动唤醒你；读取最终输出并依据退出码与 JSON 判定。
- **不要**在模型循环里反复调用 `dsh_wait_session` 来硬等 3600 秒，也不要因为单次 120 秒超时就重发任务。

| 退出码 | 含义 | 应做 |
|---|---|---|
| `0` | JSON 中 `completed=true` 且 `status="idle"` | 进入红队审查。 |
| `2` | `input_required=true`，需要人类在 DSH 桌面端审批/回答 | 汇报 `pending_input` 与上下文，停下等待人类处理；不要重发。 |
| `1` | 总预算耗尽仍超时、bridge 错误（含无法确认会话的 `BRIDGE_TIMEOUT`）或返回不完整 | 视情况向人类汇报；可显式续等同一会话（`wait_cli.py` 再来一次或短 `dsh_wait_session`），**绝不重发任务**。 |
| `130` | 后台等待被中断 | 核对会话状态后向人类汇报，不要重发。 |

## 标准闭环

1. **选项目**：调用 `dsh_list_workspaces`，让人类选择目标项目；用返回的 `path` 作为 `workspace`。不要凭记忆拼路径。
2. **选或建会话（以及模型）**：调用 `dsh_list_sessions(workspace=...)`（必要时先看 `dsh_get_binding`）。
   - 已有合适会话：调用 `dsh_bind_session(session_id, workspace)` 持久化绑定，并核对返回的 `default_workspace` / `default_session_id`。
   - 没有合适会话且人类明确授权新建：调用 `dsh_create_session(workspace, title?, bind=True)`，取得 `session_id` 并核对绑定结果。
   - 目标不存在、身份不符或归属不确定：停下向人类确认，不擅自猜测或改发。
   - 需要指定模型或思考档位时：先 `dsh_list_models`，只选返回的模型 id 与档位 id；创建时传给 `dsh_create_session(..., model=..., reasoning_effort=...)`，或对空闲会话调用 `dsh_set_session_model`。用户未要求时不要擅自切换模型；`MODEL_AMBIGUOUS` 跨提供商同名时交人类在 DSH 设置面板选择。
3. **体检**：调用 `dsh_health`。若失败，检查 DeepSeek Harness 是否运行、desktop profile 是否启用了 `dsh-bridge` 插件，以及 MCP 配置是否指向正确路径；不要重试轰炸。
4. **发任务单**：先确认目标 `status === "idle"`，再调用 `dsh_send_task(prompt=..., session_id=..., wait=False)`（省略 `session_id` 时才会使用默认绑定；为防串会话可显式传入）。任务单必须包含：任务 ID/棒次、目标、允许修改的路径范围、硬约束与红线、验收标准、必须运行的测试、期望回传的证据格式。记录返回的 `turn_id`。
5. **后台等待**：按“原生后台等待”启动 `wait_cli.py`，让 Antigravity 休眠到后台任务结束；期间不轮询、不重发。DSH 界面会实时显示执行过程。
6. **判定结果**：
   - 退出码 `0` 且 JSON `completed === true`、`status === "idle"`：进入审查。
   - 退出码 `2` 或 JSON `input_required === true`：汇报 `pending_input` 与上下文，停下等待人类处理；未获授权前不要绕过或重复发单。
   - 退出码 `1` 且 JSON `timed_out === true`：任务仍在跑；记录状态，可对同一会话显式续等，**不要重发**。多次仍无进展则汇报人类。
   - 其他错误（无法连接、鉴权失败、意外响应）：停下排查并汇报；不要循环轰炸。
7. **红队审查**：核对真实 `git diff`、新增源码、测试命令与输出、是否有硬编码/密钥/越界改动。默认反方立场；每条问题精确到文件路径、行号与可复现反例，并给出最干净的修复方案。存在 P0/P1 硬伤或明显“屎山”倾向直接判不通过。只有亲自重跑全量回归并确认通过后才可放行。
8. **返修或推进**：
   - 不通过：生成一份聚焦的返修单，列明阻塞问题、验收标准、必须重跑的全量测试，用同一 `session_id` 调 `dsh_send_task(..., wait=False)` 发送，然后再次启动后台等待。返修单要引用上一轮 `turn_id`（如果返回了）与具体失败证据。返修优先于同项目排队的新任务。
   - 通过：记录本轮 `turn_id`、最终摘要、审查结论与测试证据，然后推进到下一棒/下一任务（释放排队任务）。

## 返修护栏（强制）

- **单任务自动返修上限默认 = 2 次**。
- 计数口径：初审不通过后发出的返修单算第 1 次；第 1 次返修后的复审仍不通过，最多再发第 2 张返修单。
- 第 2 次返修后的复审仍不通过，**必须停止自动循环**：不得发送第 3 张返修单，向人类汇报任务 ID、已尝试的返修次数、每次返修的失败证据、当前阻塞点与建议下一步。
- 该上限是防死循环底线；人类明确要求“继续返修/提高上限”后，才可在该任务上重置或提升，但必须在回复中记录人类授权。

## 防死循环与停止条件

出现以下任一情况，停止自动流程并向人类汇报，不要空转重试：

- 同一任务已完成 2 次自动返修仍不通过；
- 后台等待总预算耗尽/多次续等仍 `timed_out`，或 bridge 离线、配置错误、鉴权失败；
- `SESSION_BUSY` 无法通过等待解决，或目标会话状态与用户指定不一致；
- `input_required` 需要在 DSH 桌面端由人类审批/回答；
- 任务单的验收标准相互矛盾，或施工方反复误解同一问题超过上述返修上限。

## 审查清单

1. 先核对最终摘要，但最终判断必须以**真实工作区证据**为准：`git diff`、源码、测试输出、仓库洁净度。
2. 核对任务单的允许路径与红线是否被遵守；特别注意是否误写了隔离区/真实数据目录、是否夹带密钥或本机绝对路径。
3. 核对测试是否覆盖失败路径与边界（鉴权拒绝、并发、超时、脱敏等），而非只测 happy path。
4. 每条挑刺写明：`文件路径:行号`、可复现反例、风险等级（P0/P1/P2）、最干净的修复方案。
5. 只有在你亲自重跑全量回归并确认通过后，才宣告“通过”。

## Token 与敏感信息

- `dsh_*` 工具与 `wait_cli.py` 会自动读取 `~/.dsh/commander-bridge.json`（或 `DSH_BRIDGE_CONFIG`）。**你不需要、也不应该读取该文件**。
- `wait_cli.py` 的命令行只传 `--session` 与 `--timeout`，永远不要把 Token 放进命令行、任务单、日志或对话。
- DSH 插件详情设置面板通过原生插件 Remote 通道读写绑定与会话，Token 不会出现在浏览器页面、DOM 或页面状态中；不要从页面、浏览器存储或开发者工具索取 Token。
- Bridge 只监听 `127.0.0.1`，所有 HTTP 请求都带 Bearer Token 并由常量时间比对校验；不要尝试绕过认证、跨 Origin 访问或把端口暴露到公网。
- 如果工具/后台输出中出现 `[REDACTED]` 或疑似凭据，不要复述或传播，立即停止相关操作并汇报人类。

## 任务单模板（发给 DSH）

```text
[任务/棒次] <id>
[目标] <一句话说明要交付的可验证结果>
[允许修改路径] <路径/文件范围；严禁触碰的范围另列>
[硬约束] <版本、依赖、安全、性能、兼容性、禁止事项>
[验收标准] <可检查的清单>
[必须运行的测试] <命令与预期结果>
[回传证据] <git diff 摘要、测试命令与结果、未完成事项>
```

## 回复格式（向人类）

任务完成并审查通过时，汇报：绑定的项目和 DSH 会话（`id` + 标题）、任务/棒次、`turn_id`、最终摘要要点、审查结论与亲自重跑的测试结果、是否进入下一棒。任何停止/返修/超时情况，明确列出原因、已计数返修次数与需要人类做出的决定。
