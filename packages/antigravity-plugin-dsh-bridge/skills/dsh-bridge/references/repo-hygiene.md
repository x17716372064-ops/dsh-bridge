# 目录整洁规范手册（按需读取）

适用于采用本套件的任意项目；只规定通用工程卫生，不绑定具体语言。验收前与 `.gitignore`/版本登记变更时展开。

## 一、通用目录分层

| 层 | 典型路径 | 规则 |
|---|---|---|
| 源码 | `src/`、包内业务目录、`lib/`（仅当它是源码时） | 只放可维护源码；生成代码须标头与生成命令 |
| 测试 | `tests/`、`test/`、同文件 `*.test.*` | 与被测边界对齐；夹具放测试目录，不混入生产路径 |
| 构建产物 | `dist/`、`build/`、`target/`、`coverage/`、`__pycache__/`、`node_modules/` | 不手改、不入库（除非项目明确约定）；由命令重建 |
| 临时输出 | `.tmp/`、`.tmp-*`、`*.tmp`、系统临时目录 | 只能在这类位置；任务结束即删，不留在仓库根或源码旁 |
| 文档 | `README.md`、`docs/`、`rules/`、`skills/.../references/` | 入口只放导航与命令；细则按需读取，不复制同一规则 |
| 脚本 | `scripts/`、`tools/`、插件 `server/` | 只放可重复执行的自动化；一次性脚本不进仓库 |

- 根目录只保留入口与公共配置；新文件先判断归属层级，再决定路径。
- 已有项目按现有约定归位；发现越界文件先记录，不在无关任务中顺手大改。
- 变更登记：新增公开文件/入口时同步 README 或目录导航；删除/改路径时同步引用。

## 二、可复用模板

### `AGENTS.md` 骨架

```text
# AGENTS.md
## 项目概览与目标
## 目录结构与入口（源码/测试/构建/临时区）
## 常用命令（安装、测试、构建、校验）
## 硬约束（版本、平台、依赖、安全、禁止事项）
## 修改纪律（小切片 ≤400 行、先读契约、证据回传）
## 验收前检查（全量测试、git status -sb、目录卫生）
## 单一事实源（版本/配置/文档入口）
```

### `.editorconfig`

```ini
root = true

[*]
charset = utf-8
end_of_line = lf
insert_final_newline = true
trim_trailing_whitespace = true
indent_style = space
indent_size = 2

[*.py]
indent_size = 4

[*.md]
trim_trailing_whitespace = false
```

### `.gitattributes`（统一行尾）

```gitattributes
* text=auto eol=lf
*.png binary
*.jpg binary
*.jpeg binary
*.gif binary
*.ico binary
*.zip binary
*.bat text eol=crlf
*.cmd text eol=crlf
```

- LF 为仓库内统一行尾；仅确需 CRLF 的宿主脚本（如 Windows `.bat`/`.cmd`）显式标注，改动前先确认工具链。
- 已有仓库引入时用 `git add --renormalize .` 后单独提交行尾归一化，不混入功能 diff。

### `.gitignore`（临时残留项）

```gitignore
# 临时残留
.tmp-*
*.tmp
.tmp/
*.bak

# 构建与缓存
__pycache__/
*.py[cod]
node_modules/
dist/
build/
coverage/

# 本地与编辑器噪音
.env
.env.*
.DS_Store
Thumbs.db
.idea/
.vscode/
```

- 合并到项目现有 `.gitignore` 的对应分组，不覆盖已有规则；已入库的临时文件需显式 `git rm --cached` 并在评审中说明。

## 三、临时文件零污染纪律

- 临时脚本、输出、日志、备份只写 `.tmp/` 或系统临时目录；禁止在仓库根、源码旁新建 `foo.bak`、`debug.tmp`、`.tmp-*` 后遗忘。
- 任务结束前删除自己产生的临时文件与一次性脚本；不把调试输出、截图、日志、补丁副本留在 diff 中。
- 不用 `git clean -fd` 等破坏性命令“清场”；先看 `git status -sb`，只清理确认由本任务产生的残留；用户既有改动不得纳入本次提交。
- 验收前必须运行 `git status -sb`：出现未预期的临时/备份/调试文件即阻断，修复后再验收。
- 随后核对 `git diff --stat` 与允许修改路径一致；多出的文件要么说明归属，要么移除。

## 四、文档/版本单一事实源检查清单

- [ ] 版本号只在权威清单（如 `plugin.json`、`package.json`、`pyproject.toml`、README 等项目的既定入口）定义；被镜像的副本须有生成/校验机制。
- [ ] README、SKILL、规则与手册中的命令、路径、测试计数与实际一致；规则变更同步对应测试。
- [ ] `SKILL.md` 引用的 `references/*.md` 均真实存在；新增/改名引用同一提交更新。
- [ ] 同一规则不复制到多处；需要多处使用时引用权威文件，避免形成两份可漂移的“事实”。
- [ ] 入口文档只写导航与最短命令；细节放按需手册，避免常驻上下文膨胀。
- [ ] 凭据、Token、个人绝对路径不进入文档、测试夹具或模板；示例用占位符。
- [ ] 提交前查看 `git diff` 中仅含本任务预期改动；测试、文档与规则接线一并交付。
