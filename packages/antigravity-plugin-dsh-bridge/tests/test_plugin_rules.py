"""Static self-checks that keep the commander rule, manuals and references healthy.

Only reads plugin text files; does not execute any bridge logic or modify real files.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
import tempfile
import unittest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
ROOT_README_FILE = PLUGIN_ROOT.parent.parent / "README.md"
RULE_FILE = PLUGIN_ROOT / "rules" / "dsh-bridge-commander.md"
SKILL_FILE = PLUGIN_ROOT / "skills" / "dsh-bridge" / "SKILL.md"
MODEL_PROFILES_FILE = PLUGIN_ROOT / "skills" / "dsh-bridge" / "references" / "model-profiles.md"
MANIFEST_FILE = PLUGIN_ROOT / "plugin.json"
REFERENCES_DIR = PLUGIN_ROOT / "skills" / "dsh-bridge" / "references"

RULE_MAX_LINES = 32
MANUAL_MAX_LINES = {"task-and-code-quality.md": 120, "repo-hygiene.md": 120, "autopilot.md": 100}

# Markdown inline link or HTML src/href that points to a local references/*.md file.
_REFERENCE_LINK = re.compile(
    r"""(?:\]\(\s*<?|\b(?:src|href)\s*=\s*["'])((?:\./)*references/[^)\s"'<>]+\.md)\b"""
)

# Private relay / third-party proxy channel prefixes that must never be baked into rules or manuals.
# Samples are assembled at runtime so this test file itself stays free of the literal tokens.
_PRIVATE_RELAY_PREFIXES = tuple(
    "".join(parts)
    for parts in (
        ("ccs", "-", "coco"),
        ("ccs", "_", "coco"),
        ("relay", "-", "private"),
    )
)
_FORBIDDEN_ROUTE_FILES = (RULE_FILE, MODEL_PROFILES_FILE, SKILL_FILE)

# Secret detectors: (rule name, compiled pattern). Patterns never capture group 0 into output.
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sk-style-api-key", re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}")),
    ("bearer-token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("api-key-assignment", re.compile(r"(?i)\b(?:api[_-]?key|secret|token|password)\s*[:=]\s*[\"']?[A-Za-z0-9._~+/=-]{16,}")),
)


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def parse_frontmatter(text: str) -> dict[str, str] | None:
    """Parse a tiny YAML frontmatter subset; return None when the block is absent or malformed."""
    lines = text.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for end in range(1, len(lines)):
        if lines[end].strip() == "---":
            break
    else:
        return None
    fields: dict[str, str] = {}
    for raw in lines[1:end]:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            return None
        key, value = line.split(":", 1)
        key = key.strip()
        if not key or key in fields:
            return None
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        fields[key] = value
    return fields


def validate_rule_text(text: str, max_lines: int = RULE_MAX_LINES) -> list[str]:
    """Return human-readable problems for a commander rule text (empty list = valid)."""
    problems: list[str] = []
    fields = parse_frontmatter(text)
    if fields is None:
        problems.append("规则 frontmatter 缺失或格式非法")
    elif fields.get("trigger") != "always_on":
        problems.append("规则缺少合法 frontmatter 中的 `trigger: always_on`")
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.splitlines()
    line_count = len(lines)
    if line_count > max_lines:
        problems.append(f"规则行数 {line_count} 超过上限 {max_lines}")
    body = normalized.split("---", 2)[-1] if fields is not None else normalized
    if fields is not None and not body.strip():
        problems.append("规则正文为空")
    return problems


def find_reference_links(text: str) -> list[str]:
    """Extract referenced `references/*.md` paths from a markdown document, in order, deduplicated."""
    seen: list[str] = []
    for match in _REFERENCE_LINK.finditer(text):
        target = match.group(1)
        while target.startswith("./"):
            target = target[2:]
        if target not in seen:
            seen.append(target)
    return seen


def check_reference_links(skill_text: str, skill_dir: Path) -> list[str]:
    """Return broken link targets under `skill_dir`; empty list means every reference exists."""
    broken: list[str] = []
    for target in find_reference_links(skill_text):
        if not (skill_dir / target).is_file():
            broken.append(target)
    return broken


def find_private_relay_prefixes(text: str) -> list[str]:
    """Return forbidden private relay prefixes present in ``text`` (empty list = neutral)."""
    lowered = text.lower()
    return [prefix for prefix in _PRIVATE_RELAY_PREFIXES if prefix in lowered]


def extract_risk_matrix(text: str) -> dict[str, str]:
    """Return the R0–R3 routing rows as ``{tier: row}`` from the markdown matrix."""
    rows: dict[str, str] = {}
    for line in text.splitlines():
        match = re.match(r"^\|\s*\*\*(R[0-3])\b", line)
        if match:
            rows[match.group(1)] = line
    return rows


def scan_sensitive(text: str, label: str) -> list[str]:
    """Return findings as ``label:line:rule`` only; matched secret text is never included."""
    findings: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for rule_name, pattern in _SECRET_PATTERNS:
            if pattern.search(line):
                findings.append(f"{label}:{lineno}:{rule_name}")
    return findings


class TestCommanderRule(unittest.TestCase):
    def test_rule_file_exists_and_is_utf8_readable(self) -> None:
        self.assertTrue(RULE_FILE.is_file(), f"缺少常驻规则文件: {RULE_FILE}")
        text = _read_text(RULE_FILE)
        self.assertTrue(text.strip(), "常驻规则不能为空")

    def test_rule_frontmatter_has_trigger_always_on(self) -> None:
        fields = parse_frontmatter(_read_text(RULE_FILE))
        self.assertIsNotNone(fields, "规则 frontmatter 缺失或格式非法")
        assert fields is not None
        self.assertEqual(fields.get("trigger"), "always_on")
        self.assertTrue(fields.get("name"), "frontmatter 缺少 name")
        self.assertTrue(fields.get("description"), "frontmatter 缺少 description")

    def test_rule_line_count_within_limit(self) -> None:
        text = _read_text(RULE_FILE)
        line_count = len(text.splitlines())
        self.assertLessEqual(line_count, RULE_MAX_LINES, f"常驻规则须 ≤{RULE_MAX_LINES} 行，实际 {line_count} 行")

    def test_rule_covers_mandatory_topics(self) -> None:
        text = _read_text(RULE_FILE)
        required = [
            "skills/dsh-bridge/SKILL.md",
            "三权分立",
            "Codex 只读红队",
            "默认 FAIL",
            "400 行",
            "交接",
            "bind=false",
            "idle",
            "T1/T2/T3",
            "provider",
            "不伪造完成",
            "Token",
            "不跳棒",
            "不变量与竞态窗口",
            "宿主/外部边界与降级",
            "必测反向用例（≥3 条）",
            "目录卫生",
        ]
        for needle in required:
            with self.subTest(needle=needle):
                self.assertIn(needle, text, f"常驻规则缺少必备主题: {needle}")

    def test_rule_validator_accepts_real_rule(self) -> None:
        self.assertEqual(validate_rule_text(_read_text(RULE_FILE)), [])

    def test_rule_covers_double_token_saving_and_tiered_review(self) -> None:
        text = _read_text(RULE_FILE)
        for needle in (
            "省总指挥官 Token",
            "禁止因列表首位或 `is_default: true` 默认选旗舰层",
            "diff --stat",
            "裁决摘要",
            "CODEX_NOT_FOUND",
            "禁止因列表首位或 `is_default: true` 默认选旗舰层",
            "R0 低风险",
            "R1 常规切片",
            "R2 中高风险",
            "R3 极高风险",
            "轻审/快审层",
            "常规均衡层",
            "旗舰重审层",
            "首次失败才升 `xhigh`",
            "resume",
            "codex_list_models",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text, f"常驻规则缺少双省 Token/分层路由要点: {needle}")
        self.assertLessEqual(len(text.splitlines()), 32, "常驻规则应保持 ≤32 行")
        self.assertLessEqual(len(text.splitlines()), RULE_MAX_LINES)

    def test_rule_covers_mcp_fallback_dispatch_four_elements_and_predelete(self) -> None:
        text = _read_text(RULE_FILE)
        for needle in (
            "bridge_cli.py diagnose",
            "call <tool>",
            "--args-file",
            "server/bridge_cli.py",
            "default_model",
            'reasoning_mode: "adaptive"',
            "尊重用户的 `model/provider`",
            "难度等级（T1/T2/T3）",
            "风险等级（R0/R1/R2/R3）",
            "显式传 `model`、`provider`、`reasoning_effort`",
            "严禁省略参数掉回目录 `is_default`",
            "每个工作区最多保留最近 3 条",
            "预删除",
            "保护期内会话不得清理",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text, f"常驻规则缺少 MCP 兜底/派单四要素/预删除要点: {needle}")
        self.assertLessEqual(len(text.splitlines()), 32, "常驻规则应保持 ≤32 行")

    def test_rule_covers_quality_gate_iron_laws_and_rework_without_cap(self) -> None:
        text = _read_text(RULE_FILE)
        for needle in (
            "不跳棒",
            "轻量裁决见第 14 条",
            "上一棒未通过独立审查 `PASS` 且完成验收，严禁开下一棒",
            "低耦合高内聚",
            "单向依赖",
            "单一事实源",
            "重复造轮子",
            "薄包装",
            "静默吞错",
            "返修不设固定次数上限",
            "无进展死循环",
            "会话退化",
            "桥接离线",
            "需人工输入",
            "不可逆风险",
            "[复用检查与依赖边界]",
            "server/quality_check.py",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text, f"常驻规则缺少质量门禁/防屎山/返修要点: {needle}")
        self.assertLessEqual(len(text.splitlines()), 32)
        self.assertNotIn("最多 2 次", text)
        self.assertNotIn("返修熔断", text)


class TestRuleValidatorNegative(unittest.TestCase):
    """Reverse cases: the validator must reject bad rule text without touching the real file."""

    def _write_temp(self, content: str) -> Path:
        handle = tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8", delete=False, newline="\n")
        with handle:
            handle.write(content)
        path = Path(handle.name)
        self.addCleanup(path.unlink, missing_ok=True)
        return path

    def test_rejects_missing_trigger(self) -> None:
        text = "---\nname: bad\ndescription: no trigger\n---\n\n# 规则\n"
        path = self._write_temp(text)
        problems = validate_rule_text(_read_text(path))
        self.assertTrue(any("trigger: always_on" in item for item in problems), problems)

    def test_rejects_wrong_trigger_value(self) -> None:
        text = "---\nname: bad\ntrigger: on_demand\n---\n\n# 规则\n"
        self.assertTrue(any("trigger: always_on" in item for item in validate_rule_text(text)))

    def test_rejects_missing_frontmatter(self) -> None:
        text = "# 没有 frontmatter 的规则\n"
        problems = validate_rule_text(text)
        self.assertTrue(any("frontmatter" in item for item in problems), problems)

    def test_rejects_over_line_limit(self) -> None:
        text = "---\nname: long\ntrigger: always_on\n---\n" + "\n".join(f"- 条目 {i}" for i in range(1, 61)) + "\n"
        self.assertEqual(len(text.splitlines()), 64)
        problems = validate_rule_text(text)
        self.assertTrue(any("超过上限" in item for item in problems), problems)
        # 上限按参数生效：刚好达到上限边界应通过，+1 行被拒绝。
        exact = "---\nname: edge\ntrigger: always_on\n---\n# 规则\n" + "\n".join(f"- 条目 {i}" for i in range(1, 28)) + "\n"
        self.assertEqual(len(exact.splitlines()), 32)
        self.assertEqual(validate_rule_text(exact), [])
        self.assertTrue(any("超过上限" in item for item in validate_rule_text(exact + "多出的一行\n")))
        self.assertTrue(any("超过上限" in item for item in validate_rule_text(exact, max_lines=31)))

    def test_rejects_empty_body(self) -> None:
        problems = validate_rule_text("---\nname: x\ntrigger: always_on\n---\n")
        self.assertIn("规则正文为空", problems)

    def test_rejects_unclosed_frontmatter(self) -> None:
        problems = validate_rule_text("---\nname: x\ntrigger: always_on\n# 没闭合\n")
        self.assertTrue(any("frontmatter" in item for item in problems), problems)


class TestReferencesWiring(unittest.TestCase):
    def test_skill_references_exist(self) -> None:
        skill_text = _read_text(SKILL_FILE)
        links = find_reference_links(skill_text)
        self.assertEqual(check_reference_links(skill_text, SKILL_FILE.parent), [])
        for expected in (
            "references/model-profiles.md",
            "references/task-and-code-quality.md",
            "references/repo-hygiene.md",
            "references/autopilot.md",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, links)

    def test_autopilot_manual_covers_state_machine_and_stays_neutral(self) -> None:
        text = _read_text(REFERENCES_DIR / "autopilot.md")
        self.assertLessEqual(len(text.splitlines()), 100)
        self.assertTrue(text.startswith("# "), "autopilot.md 应以一级标题开头")
        for needle in (
            "interactive", "autopilot", "workspace_key", "DSH_BRIDGE_AUTOPILOT_DIR",
            "repair_count", "pause_reason", "antigravity_index.json",
            "sync-ag", "handoff", "--to", "--format", "≤40", "退出码 `2`",
            "严格仅含 7 个白名单字段",
            "ag_env_unavailable", "ag_request_failed",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text, f"autopilot.md 缺少要点: {needle}")
        for phrase in ("有限返修", "最多 2 次", "max_repairs: 2"):
            with self.subTest(phrase=phrase):
                self.assertNotIn(phrase, text)
        self.assertEqual(find_private_relay_prefixes(text), [])
        self.assertEqual(scan_sensitive(text, "autopilot.md"), [])

    def test_skill_and_rule_wire_autopilot_state_cli(self) -> None:
        skill_text = _read_text(SKILL_FILE)
        links = find_reference_links(skill_text)
        self.assertIn("references/autopilot.md", links)
        head = skill_text.split("## 一、", 1)[0]
        self.assertIn("references/autopilot.md", head, "SKILL.md 顶部按需读取列表应包含 autopilot.md")
        self.assertEqual(links[-1], "references/autopilot.md", "autopilot.md 应接在既有按需读取条目之后")
        rule_text = _read_text(RULE_FILE)
        self.assertLessEqual(len(rule_text.splitlines()), 32)
        for needle in ("autopilot_state.py", "防失忆", "interactive", "autopilot", "handoff"):
            with self.subTest(needle=needle):
                self.assertIn(needle, rule_text, f"常驻规则缺少双模式防失忆/交接要点: {needle}")
        for phrase in ("有限返修", "最多 2 次", "返修熔断"):
            with self.subTest(phrase=phrase):
                self.assertNotIn(phrase, rule_text)

    def test_checker_detects_missing_reference(self) -> None:
        skill_text = "见 [`missing`](references/missing.md) 与 [`ok`](references/model-profiles.md)。\n"
        broken = check_reference_links(skill_text, SKILL_FILE.parent)
        self.assertEqual(broken, ["references/missing.md"])
        self.assertNotIn("references/model-profiles.md", broken)

    def test_rule_references_exist_from_plugin_root(self) -> None:
        rule_text = _read_text(RULE_FILE)
        for rel in re.findall(r"`(skills/dsh-bridge/(?:SKILL|references/[a-z-]+)\.md)`", rule_text):
            with self.subTest(rel=rel):
                self.assertTrue((PLUGIN_ROOT / rel).is_file(), f"规则引用了不存在的路径: {rel}")

    def test_plugin_script_references_exist(self) -> None:
        for path in (RULE_FILE, SKILL_FILE):
            text = _read_text(path)
            refs = sorted(set(re.findall(r"server/[a-z_]+\.py", text)))
            with self.subTest(path=path.name):
                self.assertIn("server/bridge_cli.py", refs, f"{path.name} 缺少 bridge_cli.py 引用")
            for rel in refs:
                with self.subTest(path=path.name, rel=rel):
                    self.assertTrue((PLUGIN_ROOT / rel).is_file(), f"{path.name} 引用了不存在的路径: {rel}")

    def test_new_manuals_within_line_budget(self) -> None:
        for name, limit in MANUAL_MAX_LINES.items():
            with self.subTest(name=name):
                path = REFERENCES_DIR / name
                self.assertTrue(path.is_file(), f"缺少手册: {path}")
                line_count = len(_read_text(path).splitlines())
                self.assertGreater(line_count, 0)
                self.assertLessEqual(line_count, limit)

    def test_skill_wiring_contains_required_anchors(self) -> None:
        skill_text = _read_text(SKILL_FILE)
        for needle in (
            "references/task-and-code-quality.md",
            "references/repo-hygiene.md",
            "长会话退化交接",
            "≤400 行拆棒硬门禁",
            "hygiene_check.py",
            "[不变量与竞态窗口]",
            "[宿主/外部边界与降级]",
            "[必测反向用例（≥3 条）]",
            "R0–R3",
            "is_default: true",
            "省总指挥官 Token",
            "resume",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, skill_text)

    def test_skill_covers_mcp_fallback_dispatch_and_predelete(self) -> None:
        skill_text = _read_text(SKILL_FILE)
        for needle in (
            "bridge_cli.py diagnose",
            "server/bridge_cli.py",
            "call <tool>",
            "--args-file",
            "default_model",
            'reasoning_mode: "adaptive"',
            "难度等级（T1/T2/T3）",
            "风险等级（R0/R1/R2/R3）",
            "显式传 `model`、`provider`、`reasoning_effort`",
            "严禁省略参数掉回目录 `is_default`",
            "每个工作区最多保留最近 3 条",
            "预删除",
            "保护期内会话不得清理",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, skill_text, f"SKILL.md 缺少 MCP 兜底/派单四要素/预删除要点: {needle}")

    def test_skill_hygiene_check_is_formal_not_transitional(self) -> None:
        skill_text = _read_text(SKILL_FILE)
        for phrase in ("第二棒落地后", "脚本尚不存在时跳过", "卫生检查未启用"):
            with self.subTest(phrase=phrase):
                self.assertNotIn(phrase, skill_text, "SKILL.md 仍保留过渡说法")
        self.assertIn('python "<PLUGIN_ROOT>/server/hygiene_check.py" --repo "<PROJECT_ROOT>"', skill_text)

    def test_skill_quality_gate_and_unbounded_rework(self) -> None:
        skill_text = _read_text(SKILL_FILE)
        for needle in (
            "server/quality_check.py",
            "只查当前 git 改动",
            "不跳棒",
            "返修不设固定次数上限",
            "### 7.3 分层裁决与停止条件",
            "[复用检查与依赖边界]",
            "Codex 审查 5 问必答",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, skill_text, f"SKILL.md 缺少质量门禁/返修要点: {needle}")
        for phrase in ("最多 **2 次**", "第 2 次返修仍不通过", "触发 2 次熔断", "2 次"):
            with self.subTest(phrase=phrase):
                self.assertNotIn(phrase, skill_text, "SKILL.md 仍保留旧返修次数上限表述")

    def test_quality_docs_drop_finite_rework_wording(self) -> None:
        for path in (
            ROOT_README_FILE,
            PLUGIN_ROOT / "README.md",
            MODEL_PROFILES_FILE,
            RULE_FILE,
            SKILL_FILE,
            REFERENCES_DIR / "task-and-code-quality.md",
        ):
            text = _read_text(path)
            for phrase in (
                "有限返修",
                "自动返修上限",
                "返修上限",
                "最多自动返修",
                "最多 **2 次**",
                "最多 2 次",
                "第 2 次返修后仍不通过",
                "第 2 次返修仍不通过",
                "触发 2 次熔断",
            ):
                with self.subTest(path=path.name, phrase=phrase):
                    self.assertNotIn(phrase, text, f"{path.name} 仍保留旧返修次数上限表述")

    def test_quality_manual_has_anti_patterns_reuse_contract_and_codex_questions(self) -> None:
        text = _read_text(REFERENCES_DIR / "task-and-code-quality.md")
        for needle in (
            "AI 五大反模式速查表",
            "[复用检查与依赖边界]",
            "Codex 审查 5 问必答",
            "测试剧场",
            "重复造轮子",
            "薄包装套壳",
            "静默吞错",
            "单一事实源",
            "**不变量**",
            "**缺失代码**",
            "**测试真实性**",
            "**防屎山**",
            "**验收证据**",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text, f"质量手册缺少反模式/复用检查/审查 5 问: {needle}")
        self.assertIn("## 六、Codex 审查 5 问必答", text)

    def test_model_profiles_has_r0_r3_matrix(self) -> None:
        text = _read_text(MODEL_PROFILES_FILE)
        rows = extract_risk_matrix(text)
        self.assertEqual(set(rows), {"R0", "R1", "R2", "R3"}, "缺少 R0–R3 路由矩阵行")
        for tier in ("R0", "R1", "R2", "R3"):
            self.assertRegex(rows[tier], rf"^\|\s*\*\*{tier} [^|]+\|", f"{tier} 行缺少语义标签")
        expected = {
            "R0": ("≤30 行", "`low`"),
            "R1": ("≤400 行", "`medium`"),
            "R2": ("`high`", "外部 API 适配", "原子写", "定时任务"),
            "R3": ("`high`", "`xhigh`", "首次失败才升", "硬门槛"),
        }
        labels = {
            "R0": "低风险",
            "R1": "常规切片",
            "R2": "中高风险",
            "R3": "极高风险",
        }
        for tier, needles in expected.items():
            with self.subTest(tier=tier):
                self.assertIn(labels[tier], rows[tier])
                for needle in needles:
                    self.assertIn(needle, rows[tier], f"{tier} 路由行缺少: {needle}")
        for needle in ("省总指挥官 Token", "严禁因列表首位或 `is_default: true` 默认选用旗舰层", "CODEX_NOT_FOUND", "相邻可用层", "标准/低成本渠道", "resume"):
            with self.subTest(needle=needle):
                self.assertIn(needle, text, f"模型手册缺少双省 Token/降级要点: {needle}")

    def test_model_profiles_has_four_hard_gates_for_flagship(self) -> None:
        text = _read_text(MODEL_PROFILES_FILE)
        gates_block = text.split("**4 条旗舰层硬门槛", 1)
        self.assertEqual(len(gates_block), 2, "缺少旗舰层硬门槛小节")
        body = gates_block[1].split("**选型与降级", 1)[0]
        gates = [
            line for line in body.splitlines() if re.match(r"^\d+\.\s+\*\*", line)
        ]
        self.assertEqual(len(gates), 4, f"旗舰层硬门槛应恰为 4 条，实际 {len(gates)} 条")
        gate_needles = (
            ("不可逆删除", "资金", "安全", "权限", "生产迁移"),
            ("常规均衡层 `high` 审后仍有争议", "返修 1 次仍未收敛"),
            ("跨子系统深层不变量证明",),
            ("人类", "明确"),
        )
        for index, (gate, needles) in enumerate(zip(gates, gate_needles), start=1):
            for needle in needles:
                with self.subTest(gate=index, needle=needle):
                    self.assertIn(needle, gate, f"旗舰层第 {index} 条硬门槛缺少关键语义: {needle}")


class TestChannelNeutrality(unittest.TestCase):
    """Reverse cases: routing rules must stay neutral across users, machines and live catalogs."""

    def test_detector_catches_assembled_sample(self) -> None:
        sample = "默认 " + _PRIVATE_RELAY_PREFIXES[0] + "/gpt-x 作为审查模型\n"
        self.assertEqual(find_private_relay_prefixes(sample), [_PRIVATE_RELAY_PREFIXES[0]])

    def test_rule_and_manuals_have_no_private_relay_prefix(self) -> None:
        for path in _FORBIDDEN_ROUTE_FILES:
            with self.subTest(path=path.name):
                self.assertTrue(path.is_file(), f"缺少文件: {path}")
                self.assertEqual(
                    find_private_relay_prefixes(_read_text(path)),
                    [],
                    f"{path.name} 不得包含私有中转渠道前缀",
                )

    def test_rules_directory_and_skill_have_no_private_relay_prefix(self) -> None:
        rule_files = sorted(RULE_FILE.parent.glob("*.md"))
        self.assertTrue(rule_files, "rules/ 目录下缺少规则文件")
        for path in [*rule_files, SKILL_FILE]:
            with self.subTest(path=path.name):
                self.assertEqual(
                    find_private_relay_prefixes(_read_text(path)),
                    [],
                    f"{path.name} 不得包含私有中转渠道前缀",
                )

    def test_test_file_itself_stays_literal_free(self) -> None:
        # 反向夹具在运行时拼接，源码里不应出现字面前缀。
        self.assertEqual(find_private_relay_prefixes(Path(__file__).read_text(encoding="utf-8")), [])


class TestSensitivePatterns(unittest.TestCase):
    # 测试样本在运行时拼接，避免测试文件自身命中凭据模式。
    FAKE_SK = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    FAKE_BEARER = "Bearer " + "eyJhbGciOiJIUzI1NiJ9." + "c2lnbmF0dXJl"

    def test_real_rule_and_manuals_have_no_credentials(self) -> None:
        targets = [RULE_FILE, REFERENCES_DIR / "task-and-code-quality.md", REFERENCES_DIR / "repo-hygiene.md"]
        for path in targets:
            with self.subTest(path=path.name):
                self.assertEqual(scan_sensitive(_read_text(path), path.name), [])

    def test_detects_sk_style_key(self) -> None:
        text = "第一行\napi = \"" + self.FAKE_SK + "\"\n"
        self.assertEqual(scan_sensitive(text, "sample.md"), ["sample.md:2:sk-style-api-key"])

    def test_detects_bearer_token(self) -> None:
        text = "Authorization: " + self.FAKE_BEARER + "\n"
        self.assertEqual(scan_sensitive(text, "sample.md"), ["sample.md:1:bearer-token"])

    def test_findings_report_location_and_rule_only_not_value(self) -> None:
        text = "正常文本\n" + self.FAKE_SK + "\n" + "Authorization: " + self.FAKE_BEARER + "\n"
        findings = scan_sensitive(text, "docs/leak.md")
        self.assertEqual(len(findings), 2)
        self.assertEqual(
            findings,
            ["docs/leak.md:2:sk-style-api-key", "docs/leak.md:3:bearer-token"],
        )
        joined = "\n".join(findings)
        secret_fragments = [self.FAKE_SK, self.FAKE_SK[3:], self.FAKE_BEARER.split(" ", 1)[1], "c2lnbmF0dXJl"]
        for fragment in secret_fragments:
            with self.subTest(fragment=fragment[:6]):
                self.assertNotIn(fragment, joined)
        for finding in findings:
            with self.subTest(finding=finding):
                self.assertRegex(finding, r"^[^:]+:\d+:[a-z0-9-]+$")

    def test_plain_prose_is_not_flagged(self) -> None:
        text = "绝不输出 Token；Authorization: Bearer <token> 仅为占位符。\n"
        self.assertEqual(scan_sensitive(text, "sample.md"), [])


class TestPluginManifest(unittest.TestCase):
    def test_plugin_json_parses_and_has_required_fields(self) -> None:
        data = json.loads(_read_text(MANIFEST_FILE))
        self.assertIsInstance(data, dict)
        for field in ("name", "version", "description"):
            with self.subTest(field=field):
                self.assertIn(field, data)
                self.assertIsInstance(data[field], str)
                self.assertTrue(data[field].strip())
        self.assertEqual(data["name"], "dsh-bridge")


class TestHotSessionTieringAndThriftRules(unittest.TestCase):
    """v0.4.7: hot-session three-tier reuse, golden thrift rules and no legacy rework cap."""

    QUALITY_MANUAL = REFERENCES_DIR / "task-and-code-quality.md"
    THRIFT_DOCS = (RULE_FILE, SKILL_FILE, QUALITY_MANUAL)

    def test_skill_replaces_mechanical_new_session_with_hot_reuse_tiers(self) -> None:
        skill = _read_text(SKILL_FILE)
        self.assertIn("### 2.2 同项目热会话优先复用，精确三档线换新", skill)
        self.assertNotIn("新任务/新棒次开新会话", skill)
        section = skill.split("### 2.2 ", 1)[1].split("### 2.3 ", 1)[0]
        for needle in (
            "同项目热会话优先复用",
            "<150K tokens：坚决不换",
            "软阈值 200K",
            "达到且当前棒次/子任务已收尾",
            "紧凑交接换新",
            "硬阈值 300K",
            'status === "idle"',
            "绝不半路强打断",
            "下一轮边界强制紧凑交接换新",
            "换新 4 条门槛",
            "跨项目",
            "退化信号（循环、反复误解、无增量）",
            "无关大主题",
            "人类明确要求新开",
            "同一任务的返修/复审留在原会话",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, section, f"SKILL 2.2 缺少热会话三档线要点: {needle}")

    def test_golden_rules_present_in_skill_and_quality_manual(self) -> None:
        for path in (SKILL_FILE, self.QUALITY_MANUAL):
            text = _read_text(path)
            with self.subTest(path=path.name):
                self.assertIn("「高质量 × 极致省额」7 条黄金法则", text)
            for needle in (
                "20% 边界一次钉死",
                "`文件:行`",
                "复用清单",
                "反事实边界",
                "禁塞大段源码或全量 diff",
                "倒金字塔稳定前缀",
                "固定约束置顶",
                "变动证据置尾",
                "同热会话锁死 `model/provider`",
                "反巨文件",
                ">500 行",
                "小模块",
                "静默验证",
                "定向 `-q`",
                "全量 `-q`",
                "增量返修只传引用",
                "`turn_id`",
                "最干净修法",
            ):
                with self.subTest(path=path.name, needle=needle):
                    self.assertIn(needle, text, f"{path.name} 缺少黄金法则要点: {needle}")

    def test_rule_aligns_hot_reuse_tiers_thrift_and_line_budget(self) -> None:
        rule = _read_text(RULE_FILE)
        self.assertLessEqual(len(rule.splitlines()), RULE_MAX_LINES)
        for needle in (
            "热会话复用三档线",
            "同项目热会话优先复用",
            "<150K tokens 坚决不换",
            "软阈值 200K",
            "硬阈值 300K",
            'status === "idle"',
            "绝不半路强打断",
            "下一轮边界强制紧凑交接换新",
            "退化信号（循环/反复误解/无增量）",
            "20% 边界一次钉死",
            "反事实边界",
            "倒金字塔稳定前缀",
            "同热会话锁死 `model/provider`",
            ">500 行定向读取",
            "小模块",
            "定向 `-q`",
            "收尾 1 次全量 `-q`",
            "`turn_id`",
            "最干净修法",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, rule, f"常驻规则缺少热会话三档线/省额纪律: {needle}")
        self.assertEqual(validate_rule_text(rule), [])

    def test_model_profiles_cover_cold_start_cost_and_lock_model_provider(self) -> None:
        text = _read_text(MODEL_PROFILES_FILE)
        for needle in (
            "冷启动",
            "200K",
            "<150K tokens 坚决不换",
            "软阈值 200K",
            "硬阈值 300K",
            'status === "idle"',
            "绝不半路强打断",
            "下一轮边界强制紧凑交接换新",
            "同热会话锁死 `model/provider`",
            "同项目热会话优先复用",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text, f"模型手册缺少冷启动/缓存锁定要点: {needle}")

    def test_v047_docs_drop_bounded_rework_wording(self) -> None:
        for path in (RULE_FILE, SKILL_FILE, MODEL_PROFILES_FILE, self.QUALITY_MANUAL):
            text = _read_text(path)
            for phrase in (
                "最多 2 次",
                "最多 2 次/有限返修",
                "有限返修",
                "返修上限",
                "自动返修上限",
                "最多自动返修",
                "最多 **2 次**",
                "返修熔断",
            ):
                with self.subTest(path=path.name, phrase=phrase):
                    self.assertNotIn(phrase, text, f"{path.name} 仍保留旧返修上限表述: {phrase}")


class TestV049EfficientReviewAndFlashTuning(unittest.TestCase):
    """v0.4.9: concrete failure path gate, locked re-review scope, 200K–300K rules, flash tuning."""

    QUALITY_MANUAL = REFERENCES_DIR / "task-and-code-quality.md"

    def test_skill_22_has_200k_300k_rework_tiers(self) -> None:
        skill = _read_text(SKILL_FILE)
        section = skill.split("### 2.2 ", 1)[1].split("### 2.3 ", 1)[0]
        for needle in (
            "200K–300K 区间细则",
            "派发新棒次/新子任务时上下文已达 200K–300K",
            "直接紧凑交接换新",
            "T1 极小收口（1–5 处小修）",
            "留在原热会话",
            "重返修",
            "已 ≥300K",
            "等当前轮 `status === \"idle\"` 后换新",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, section, f"SKILL 2.2 缺少 200K–300K 返修细则: {needle}")

    def test_skill_71_and_73_have_efficient_review_rules(self) -> None:
        skill = _read_text(SKILL_FILE)
        sec_71 = skill.split("### 7.1 ", 1)[1].split("### 7.2 ", 1)[0]
        sec_73 = skill.split("### 7.3 ", 1)[1].split("## 八、", 1)[0]
        shared = (
            "高效审查与返修收敛",
            "Concrete Failure Path",
            "净正向原则",
            "普通使用或合理并发下真实可复现的 P0/P1",
            "极端微秒级理论边缘",
            "风格偏好",
            "软行数告警",
            "P2 记账不阻断",
            "复审锁范围",
            "第 2 轮复审起",
            "上轮清单是否清零",
            "本轮补丁自身有无新回归",
            "禁止全量重新加码",
        )
        for section_name, section in (("7.1", sec_71), ("7.3", sec_73)):
            for needle in shared:
                with self.subTest(section=section_name, needle=needle):
                    self.assertIn(needle, section, f"SKILL {section_name} 缺少高效审查/返修收敛要点: {needle}")
        for needle in ("不得把 P0/P1 降级成 P2 逃避阻断", "P0/P1 清零门槛不变", "返修不设固定次数上限"):
            with self.subTest(needle=needle):
                self.assertIn(needle, sec_73, f"SKILL 7.3 不得弱化既有阻断门槛: {needle}")

    def test_quality_manual_has_blocking_boundary_and_micro_slices(self) -> None:
        text = _read_text(self.QUALITY_MANUAL)
        line_count = len(text.splitlines())
        self.assertLessEqual(line_count, 120, f"task-and-code-quality.md 须 ≤120 行，实际 {line_count} 行")
        for needle in (
            "≤350 行微切片防并发漏角落",
            "≤350 行有效 diff",
            "单切片单不变量",
            "阻断分界（Concrete Failure Path）",
            "真实可复现并造成实际破坏",
            "极端微秒级理论边缘",
            "强制归 **P2 记账不阻断**",
            "复审锁范围",
            "上轮清单是否清零",
            "本轮补丁自身有无新回归",
            "禁止全量重新加码",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text, f"质量手册缺少阻断分界/微切片/复审锁要点: {needle}")

    def test_model_profiles_flash_tuning_is_generic_and_covers_tiers(self) -> None:
        text = _read_text(MODEL_PROFILES_FILE)
        deepseek = text.split("### 3.5 ", 1)[1].split("### 3.6 ", 1)[0]
        for needle in (
            "`deepseek-v4.1-flash-1214` 实战调档建议",
            "通用模型中立，不锁死其他模型",
            "仅当实时目录返回该 id/档位时适用",
            "T1 用 `low`",
            "T2 用 `high`",
            "T3 涉及并发/锁/共享状态时 `high` 起步，必要时升 `max`",
            "≤350 行微切片",
            "压低返修",
            "200K–300K 细则",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, deepseek, f"DeepSeek 小节缺少 flash 实战调档要点: {needle}")
        self.assertEqual(find_private_relay_prefixes(text), [], "模型手册不得硬编码私有代理前缀")


if __name__ == "__main__":
    unittest.main()
