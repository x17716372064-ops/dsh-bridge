# 双模式防失忆状态与交接（autopilot）

> 按需读取：仅在启用防失忆状态、暂停/恢复托管、导出交接单或同步 Antigravity 会话索引时读取本手册。

## 一、两种模式

| 模式 | 适用场景 | 行为 |
| --- | --- | --- |
| `interactive` | 日常 `@dsh-bridge` 协同 | 人类在环，逐单确认；状态只作防失忆记录 |
| `autopilot` | 全自动托管 | 指挥官按状态文件续棒/返修，停机条件命中即暂停并汇报 |

- 同一工作区同一时间只有一个归属 `commander`：`dsh-gemini` 或 `antigravity`。
- 不设固定返修次数上限；只记录 `repair_count` 与 `pause_reason`。无进展死循环、会话退化、桥接离线、需人工输入或不可逆风险时 `pause` 并汇报。
- 返修留原会话；新棒或交接后开新会话。

## 二、状态文件与隔离

- CLI：`python "<PLUGIN_ROOT>/server/autopilot_state.py" <子命令>`（仅标准库）。
- 目录：`~/.dsh/autopilot/`，可用环境变量 `DSH_BRIDGE_AUTOPILOT_DIR` 覆盖；绝不写入业务仓库。
- 每个项目独立文件 `<workspace_key>.json`：`workspace_key` = 归一化绝对路径（统一 `/`、Windows 盘符与路径小写、去尾斜杠）的 SHA-256 前 16 位。
- 原子写：同目录临时文件 + `fsync` + `os.replace`，失败清理临时文件，避免半写。
- 敏感键名拦截：递归检查待写字段键名（忽略大小写），命中 `token`、`api_key`、`apikey`、`csrf`、`secret`、`password`、`credential`、`authorization`、`cookie` 等即拒绝，退出码 `2`，原文件保持不变。
- 不读取 `~/.dsh/.credentials.yaml`、`~/.codex/` 凭据或任何环境变量中的令牌。

## 三、子命令速查

| 子命令 | 作用 | 关键点 |
| --- | --- | --- |
| `enable --workspace <p> [--mode interactive\|autopilot] [--commander dsh-gemini\|antigravity]` | 启用并初始化状态 | 缺省 `interactive` / `dsh-gemini`；重复启用保留 `context`、`antigravity_ids` |
| `status --workspace <p>` | 查询 | 未启用返回 `{"enabled": false}`，不创建任何文件 |
| `update --workspace <p> [--patch JSON] [--mode M] [--commander C] [--repair-count N] [--pause-reason R]` | 合并状态 | `--patch` 须为非空 JSON 对象；受保护字段不可改；`repair_count` 可为任意非负整数 |
| `pause --workspace <p> --reason <r>` | 暂停自动推进 | 写入 `pause_reason` 并保留现场 |
| `resume --workspace <p>` | 解除暂停 | 清空 `pause_reason` |
| `disable --workspace <p>` | 停用 | `enabled=false`，保留审计字段；再次 `status` 仍可见但 `enabled=false` |
| `list` | 列出全部项目 | 损坏/非对象 JSON 跳过并记入 `warnings`（stderr 同步输出），不崩溃 |
| `handoff --workspace <p> [--to dsh-gemini\|antigravity] [--format md\|json]` | 导出交接单 | 省略 `--to` 只读导出；指定 `--to` 才原子移交 `commander` 并更新 `handoff_at`；`md` ≤40 行 |
| `sync-ag [--workspace <p>] [--timeout 秒]` | 同步 Antigravity 会话元数据 | 见第四节 |

非法 `mode`、非法 `commander`、非法 JSON patch、空 patch、敏感键、受保护字段或参数错误均返回退出码 `2` 且不落盘；JSON 输出 `{"ok": false, "reason": ..., "error": ...}`。

## 四、sync-ag 脱敏索引

- 仅从合法注入的 Antigravity 运行时环境读取 `ANTIGRAVITY_LS_ADDRESS`（`host:port`）与 `ANTIGRAVITY_CSRF_TOKEN`，仅在内存中用于请求头 `x-antigravity-csrf-token`。
- 地址校验：只接受 `host:port` 或 `http://host:port`，拒绝 `@` 用户信息、非 HTTP scheme、多余 path/query/fragment、非法端口；解析出的**所有** IP 必须为回环地址（`127.0.0.0/8` 或 `::1`），否则返回 `ag_invalid_address`，绝不发请求、不跟随重定向。
- 调用官方 `POST http://<address>/product.v1.ConversationService/ListConversations`，带 `Content-Type: application/json` 与 `Connect-Protocol-Version: 1`，请求体 `{"pageSize":100,"includeArchived":false}`。
- 索引文件：显式 `--workspace` 时写项目隔离的 `antigravity_index.<workspace_key>.json`，`list` 只把该索引展示给对应项目；省略 `--workspace` 时写全局 `antigravity_index.json`。
- 写入索引的会话条目**严格仅含 7 个白名单字段**：`id`、`title`、`summary`、`runState`、`updateTime`、`projectId`、`environmentId`；消息原文、截图、令牌、CSRF、地址与其他字段一律丢弃。
- 值级脱敏：所有落盘与输出的字符串都会替换当前 CSRF 精确值及 `Bearer`、JWT、`sk-`/`ghp_`/`AKIA`、`csrf=...`、`password=...` 等秘密形态；`title`/`summary` 先脱敏再截断到 200 字符，控制字符压成空格。
- 响应映射：`annotations.title`（回退 `metadata.title`/`title`）→ `title`；`state.summary`/`summary` → `summary`；`state.runState`、`state.updateTime`；`metadata.projectId`、`metadata.environmentId`；`id`（回退 `conversationId`）。
- 降级：缺少地址或 CSRF → `{"ok": false, "reason": "ag_env_unavailable"}`，不建、不损坏索引；非回环或非法地址 → `ag_invalid_address`；连接失败、超时、HTTP 非 2xx、非法 JSON、响应缺少 `conversations` 列表 → `{"ok": false, "reason": "ag_request_failed"}`；写入失败（如 `os.replace` 报错）→ `{"ok": false, "reason": "ag_write_failed"}`，不抛堆栈、旧文件保持不变。错误文本服务端脱敏，不打印地址凭据、CSRF 或堆栈。降级退出码为 `0`，按 `ok/reason` 判定。
- 状态字段约束：`update --patch` 只接受 `mode`/`commander`/`repair_count`/`pause_reason`/`context`/`antigravity_ids`/`enabled`；`context` 只收 ≤24 个安全键名的有界标量（字符串 ≤240 字符），敏感键名或秘密形态的值一律拒绝。
- 仅在显式传 `--workspace` 且该项目状态已启用时，把存在的 `ANTIGRAVITY_PROJECT_ID` / `ANTIGRAVITY_ENVIRONMENT_ID` / `ANTIGRAVITY_CONVERSATION_ID` 以 `antigravity_ids` 记入该项目状态；绝不写 CSRF。

## 五、交接单约定

- 接棒方先 `status` / `list` 核对 `workspace_key`、`mode`、`commander`、`repair_count`、`pause_reason` 与 `context`，再按技能继续。
- `handoff --format md` 输出紧凑 Markdown，总行数 ≤40（`context` 最多展开 12 项，超长截断并提示改用 `--format json`）。
- 交接单不包含任何凭据、聊天原文或环境变量值；`--format json` 输出 `source=readonly|written` 与完整状态。
- 验收仍默认 FAIL，证据与测试要求不因交接而放宽。
