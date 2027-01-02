#!/usr/bin/env python3
"""Dual-mode anti-amnesia state machine for dsh-bridge (stdlib only).

Each project owns ``<workspace_key>.json`` under ``~/.dsh/autopilot``
(override with ``DSH_BRIDGE_AUTOPILOT_DIR``). Sensitive keys and secret-shaped
values are rejected or redacted, writes are atomic, and Antigravity sync only
contacts loopback addresses and exports whitelisted, redacted metadata.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Mapping

MODES = ("interactive", "autopilot")
COMMANDERS = ("dsh-gemini", "antigravity")
INDEX_NAME = "antigravity_index.json"
INDEX_FIELDS = (
    "id", "title", "summary", "runState", "updateTime", "projectId", "environmentId",
)
SENSITIVE_KEY_PARTS = (
    "token", "api_key", "apikey", "api-key", "csrf", "secret",
    "password", "passwd", "credential", "authorization", "cookie",
)
PROTECTED_FIELDS = ("workspace", "workspace_key", "mode", "commander", "handoff_at", "created_at")
STATE_FIELDS = frozenset({
    "mode", "commander", "repair_count", "pause_reason", "context", "antigravity_ids", "enabled",
})
LIST_FIELDS = (
    "workspace", "mode", "commander", "enabled", "repair_count",
    "pause_reason", "handoff_at", "updated_at",
)
AG_ENV_IDS = (
    ("ANTIGRAVITY_PROJECT_ID", "antigravity_project_id"),
    ("ANTIGRAVITY_ENVIRONMENT_ID", "antigravity_environment_id"),
    ("ANTIGRAVITY_CONVERSATION_ID", "antigravity_conversation_id"),
)
CONTEXT_MAX_ITEMS = 24
SCALAR_MAX_LEN = 240
TEXT_MAX_LEN = 200
DEFAULT_AG_TIMEOUT = 5.0
HANDOFF_MAX_LINES = 40
REDACTED = "[REDACTED]"
_LINE_BREAKS = {
    "\r": "\\r", "\n": "\\n", "\v": "\\v", "\f": "\\f",
    "\x1c": "\\n", "\x1d": "\\n", "\x1e": "\\n", "\x85": "\\n",
    "\u2028": "\\n", "\u2029": "\\n",
}
_BREAK_CHARS = re.compile(r"[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]+")
_SECRET_PATTERNS = (
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]{8,}"), "Bearer " + REDACTED),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}"), REDACTED),
    (
        re.compile(r"(?<![A-Za-z0-9_\-])(?:sk|pk|ghp|gho|ghu|ghs|ghr|github_pat)[-_][A-Za-z0-9_\-]{8,}"),
        REDACTED,
    ),
    (re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}"), REDACTED),
    (
        re.compile(
            r"(?i)\b(?:[a-z0-9]+[-_])*csrf(?:[-_][a-z0-9]+)*\b\s*[:=]\s*[\"']?[A-Za-z0-9._~+/=\-]{4,}[\"']?"
        ),
        "csrf=" + REDACTED,
    ),
    (
        re.compile(
            r"(?i)\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|secret|password)\b"
            r"\s*[:=]\s*[\"']?[A-Za-z0-9._~+/=\-]{8,}[\"']?"
        ),
        REDACTED,
    ),
    (
        re.compile(r"(?is)-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----"),
        REDACTED,
    ),
)
_DRIVE = re.compile(r"^[a-zA-Z]:")
_KEY_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,39}$")
_HOST_PORT = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9.\-]{0,252}[A-Za-z0-9])?):(\d{1,5})$")
_BRACKET_PORT = re.compile(r"^\[([0-9A-Fa-f:.]+)\]:(\d{1,5})$")
_BARE_V6_PORT = re.compile(r"^([0-9A-Fa-f:]+):(\d{1,5})$")
_SCOPED_INDEX = re.compile(r"^antigravity_index\.([0-9a-f]{16})\.json$")
_HANDOFF_GUIDE = (
    "## 接管方必读\n"
    "- 先 `status`/`list` 核对本工作区状态，再按 `references/autopilot.md` 续棒。\n"
    "- 不设固定返修次数上限；无进展死循环、会话退化、桥接离线、需人工输入或不可逆风险时停下汇报。\n"
    "- 不读凭据、不输出 Token/CSRF，不把聊天原文或环境变量写入状态；只读本状态文件。\n"
    "- 返修留原会话；新棒/交接后新开会话；只有 `--to <commander>` 才移交归属。"
).splitlines()


class StateError(Exception):
    """Structured failure with a stable exit code; never carries secret values."""

    def __init__(self, code: str, message: str, exit_code: int = 2) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code


def _secrets(extra: tuple[str, ...] = ()) -> tuple[str, ...]:
    raw = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
    candidates = {*extra, raw, raw.strip()}
    return tuple(sorted((item for item in candidates if len(item) >= 4), key=len, reverse=True))


def redact_text(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Replace exact known secrets and secret-shaped spans with a marker."""
    cleaned = text
    for secret in _secrets(extra_secrets):
        cleaned = cleaned.replace(secret, REDACTED)
    previous = None
    while cleaned != previous:
        previous = cleaned
        for pattern, replacement in _SECRET_PATTERNS:
            cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def _redact_obj(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _redact_obj(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_obj(item) for item in value]
    return redact_text(value) if isinstance(value, str) else value


def _validate(value: Any, path: str = "$", *, check_values: bool = True) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, str) and any(part in key.lower() for part in SENSITIVE_KEY_PARTS):
                raise StateError("sensitive_key_rejected", f"sensitive key rejected at {path}.{key}")
            _validate(item, f"{path}.{key}", check_values=check_values)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _validate(item, f"{path}[{index}]", check_values=check_values)
    elif check_values and isinstance(value, str):
        known_secret = any(secret in value for secret in _secrets())
        shaped = any(pattern.search(value) for pattern, _replacement in _SECRET_PATTERNS)
        if known_secret or shaped:
            raise StateError("sensitive_value_rejected", f"secret-shaped value rejected at {path}")


def assert_no_secret_values(value: Any, path: str = "$") -> None:
    _validate(value, path)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write raw bytes atomically: same-directory temp file, fsync, then os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".autopilot-", suffix=".tmp", dir=str(path.parent))
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(5):
            try:
                os.replace(temp_path, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        if temp_path.exists():
            temp_path.unlink()


def atomic_write_json(path: Path, payload: Any) -> None:
    """Validate, serialize and atomically replace a JSON file."""
    _validate(payload)
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    _atomic_write_bytes(path, text.encode("utf-8"))


def normalize_workspace(path: str) -> str:
    """Unify separators, lowercase Windows paths, drop trailing slash."""
    raw = path.strip().strip('"').strip("'").replace("\\", "/")
    if not raw:
        raise StateError("invalid_workspace", "workspace path must not be empty")
    if raw.startswith("//?/"):
        raw = raw[4:]
    if _DRIVE.match(raw) or raw.startswith("//") or os.name == "nt":
        raw = raw.lower()
    norm = os.path.normpath(raw).replace("\\", "/")
    if norm.startswith("//"):
        return "//" + norm.strip("/")
    if _DRIVE.match(norm):
        norm = norm.rstrip("/")
        return norm + "/" if norm.endswith(":") else norm
    return norm.rstrip("/") or "/"


def workspace_key(path: str) -> str:
    return hashlib.sha256(normalize_workspace(path).encode("utf-8")).hexdigest()[:16]


def state_dir() -> Path:
    override = os.environ.get("DSH_BRIDGE_AUTOPILOT_DIR", "").strip()
    return Path(override).expanduser() if override else Path.home() / ".dsh" / "autopilot"


def _state_path(workspace: str) -> Path:
    return state_dir() / f"{workspace_key(workspace)}.json"


def _index_path(workspace: str | None) -> Path:
    name = INDEX_NAME if workspace is None else f"antigravity_index.{workspace_key(workspace)}.json"
    return state_dir() / name


def _emit(payload: Any) -> None:
    print(json.dumps(_redact_obj(payload), ensure_ascii=False, indent=2, sort_keys=True))


def _warn(message: str) -> None:
    print(json.dumps({"warning": redact_text(message)}, ensure_ascii=False), file=sys.stderr)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _read_json(path: Path) -> tuple[Any, str | None]:
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError) as exc:
        return None, f"{path.name}: unreadable or corrupt JSON ({type(exc).__name__})"


def _load_state(workspace: str) -> tuple[dict[str, Any] | None, str | None]:
    data, warning = _read_json(_state_path(workspace))
    if data is not None and not isinstance(data, dict):
        return None, f"{workspace_key(workspace)}.json: state root is not an object"
    return data, warning


def _require_enabled(ws: str) -> dict[str, Any]:
    state, warning = _load_state(ws)
    if state is None or state.get("enabled") is not True:
        detail = f" ({warning})" if warning else ""
        raise StateError("not_enabled", f"autopilot state is not enabled for this workspace{detail}")
    return state


def _persist(ws: str, state: dict[str, Any], stamp: str | None = None) -> None:
    state["updated_at"] = stamp or _now()
    state.pop("max_repairs", None)
    _validate(state)
    atomic_write_json(_state_path(ws), state)


def _check_choice(value: str, allowed: tuple[str, ...], label: str) -> None:
    if value not in allowed:
        raise StateError(f"invalid_{label}", f"{label} must be one of {', '.join(allowed)}")


def _new_state(ws: str, mode: str, commander: str) -> dict[str, Any]:
    base = {
        "enabled": True,
        "mode": mode,
        "commander": commander,
        "workspace": ws,
        "workspace_key": workspace_key(ws),
    }
    return base | {
        "created_at": _now(),
        "updated_at": _now(),
        "handoff_at": None,
        "repair_count": 0,
        "pause_reason": None,
        "context": {},
        "antigravity_ids": {},
    }


def _safe_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if not isinstance(value, str):
        raise StateError("invalid_value", "only bounded scalars are allowed in context")
    if len(value) > SCALAR_MAX_LEN:
        raise StateError("value_too_long", f"string value exceeds {SCALAR_MAX_LEN} characters")
    assert_no_secret_values(value)
    return value


def _sanitize_context(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise StateError("invalid_context", "context must be a JSON object of scalars")
    if len(raw) > CONTEXT_MAX_ITEMS:
        raise StateError("context_too_large", f"context may hold at most {CONTEXT_MAX_ITEMS} entries")
    cleaned: dict[str, Any] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not _KEY_SAFE.match(key):
            raise StateError("invalid_context_key", "context keys must be short safe identifiers")
        if any(part in key.lower() for part in SENSITIVE_KEY_PARTS):
            raise StateError("sensitive_key_rejected", "sensitive key rejected inside context")
        cleaned[key] = _safe_scalar(value)
    return cleaned


def cmd_enable(args: argparse.Namespace) -> int:
    ws = normalize_workspace(args.workspace)
    mode, commander = args.mode or "interactive", args.commander or "dsh-gemini"
    _check_choice(mode, MODES, "mode")
    _check_choice(commander, COMMANDERS, "commander")
    existing, _ = _load_state(ws)
    enabled = existing is not None and existing.get("enabled") is True
    state = existing if enabled else _new_state(ws, mode, commander)
    state.update(mode=mode, commander=commander, enabled=True)
    for key, fallback in (("repair_count", 0), ("pause_reason", None), ("handoff_at", None),
                          ("context", {}), ("antigravity_ids", {})):
        state.setdefault(key, fallback)
    state["context"] = _sanitize_context(state.get("context"))
    _persist(ws, state)
    _emit({"ok": True, "state": state})
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    ws = normalize_workspace(args.workspace)
    state, warning = _load_state(ws)
    if state is None or state.get("enabled") is not True:
        _emit({"enabled": False, **({"warning": warning} if warning else {})})
        return 0
    _emit({"enabled": True, "workspace_key": workspace_key(ws), "state": state})
    return 0


def _parse_patch(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise StateError("invalid_patch", f"patch is not valid JSON ({type(exc).__name__})") from exc
    if not isinstance(parsed, dict) or not parsed:
        raise StateError("invalid_patch", "patch must be a non-empty JSON object")
    _validate(parsed, check_values=False)
    blocked = sorted(key for key in parsed if key in PROTECTED_FIELDS)
    if blocked:
        raise StateError("protected_field", f"patch may not set: {', '.join(blocked)}")
    return parsed


def _validated_patch(patch: dict[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(patch) - STATE_FIELDS)
    if unknown:
        raise StateError("unknown_field", f"unsupported state fields: {', '.join(unknown)}")
    for name, allowed in (("mode", MODES), ("commander", COMMANDERS)):
        if name in patch:
            _check_choice(patch[name], allowed, name)
    if "enabled" in patch and not isinstance(patch["enabled"], bool):
        raise StateError("invalid_enabled", "enabled must be a boolean")
    if "repair_count" in patch:
        count = patch["repair_count"]
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            raise StateError("invalid_repair_count", "repair_count must be an integer >= 0")
    if "pause_reason" in patch:
        reason = patch["pause_reason"]
        if reason is not None and not isinstance(reason, str):
            raise StateError("invalid_pause_reason", "pause_reason must be a string or null")
        patch["pause_reason"] = _safe_scalar(reason[:SCALAR_MAX_LEN] or None) if reason is not None else None
    if "context" in patch:
        patch["context"] = _sanitize_context(patch["context"])
    if "antigravity_ids" in patch:
        raw_ids = patch["antigravity_ids"]
        known = {target for _env, target in AG_ENV_IDS}
        if not isinstance(raw_ids, dict) or set(raw_ids) - known:
            raise StateError("invalid_field", "antigravity_ids may only hold known non-sensitive ids")
        patch["antigravity_ids"] = {
            key: _safe_scalar(item)
            for key, item in raw_ids.items()
            if isinstance(item, str) and item
        }
    return patch


def cmd_update(args: argparse.Namespace) -> int:
    ws = normalize_workspace(args.workspace)
    patch = _parse_patch(args.patch) if args.patch is not None else {}
    for name, value, allowed in (("mode", args.mode, MODES), ("commander", args.commander, COMMANDERS)):
        if value is not None:
            _check_choice(value, allowed, name)
            patch[name] = value
    if args.repair_count is not None:
        if args.repair_count < 0:
            raise StateError("invalid_repair_count", "repair_count must be >= 0")
        patch["repair_count"] = args.repair_count
    if args.pause_reason is not None:
        patch["pause_reason"] = args.pause_reason
    if args.patch is None and not patch:
        raise StateError("empty_patch", "update requires --patch or at least one field option")
    state = _require_enabled(ws)
    state.update(_validated_patch(patch))
    _persist(ws, state)
    _emit({"ok": True, "state": state})
    return 0


def cmd_lifecycle(args: argparse.Namespace, action: str) -> int:
    ws = normalize_workspace(args.workspace)
    state = _require_enabled(ws)
    if action == "pause":
        reason = args.reason or "manual"
        assert_no_secret_values(reason)
        state["pause_reason"] = reason[:SCALAR_MAX_LEN]
    elif action == "resume":
        state["pause_reason"] = None
    else:
        state.update(enabled=False, pause_reason=None, disabled_at=_now())
    _persist(ws, state)
    _emit({"ok": True, "state": state})
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    directory = state_dir()
    entries: list[dict[str, Any]] = []
    warnings: list[str] = []
    indexes: dict[str, dict[str, Any]] = {}
    global_index: Any = None
    paths = sorted(directory.glob("*.json"), key=lambda item: item.name) if directory.is_dir() else []
    for path in paths:
        data, warning = _read_json(path)
        scoped = _SCOPED_INDEX.match(path.name)
        if path.name == INDEX_NAME or scoped:
            if warning:
                warnings.append(warning)
            elif not isinstance(data, dict) or not isinstance(data.get("conversations"), list):
                warnings.append(f"{path.name}: index root is not an object")
            elif scoped:
                indexes[scoped.group(1)] = {
                    "count": len(data["conversations"]),
                    "synced_at": data.get("synced_at"),
                }
            else:
                global_index = data
        elif warning:
            warnings.append(warning)
        elif not isinstance(data, dict):
            warnings.append(f"{path.name}: JSON root is not an object")
        else:
            entries.append({key: data.get(key) for key in LIST_FIELDS} | {"file": path.name})
    for entry in entries:
        own_index = indexes.get(entry["file"][:-len(".json")])
        if own_index:
            entry["antigravity_index"] = own_index
    for warning in warnings:
        _warn(warning)
    payload: dict[str, Any] = {"ok": True, "dir": str(directory), "projects": entries, "warnings": warnings}
    if global_index is not None:
        payload["antigravity_index"] = {"count": len(global_index["conversations"]),
                                        "synced_at": global_index.get("synced_at")}
    _emit(payload)
    return 0


def _one_line(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    for char, replacement in _LINE_BREAKS.items():
        text = text.replace(char, replacement)
    return text


def _render_markdown(ws: str, state: Mapping[str, Any], source: str) -> str:
    mode = _one_line(state.get("mode"))
    commander = _one_line(state.get("commander"))
    enabled = bool(state.get("enabled"))
    repair_count = state.get("repair_count", 0)
    pause_reason = _one_line(state.get("pause_reason") or "无")
    handoff_at = _one_line(state.get("handoff_at") or "无")
    updated_at = _one_line(state.get("updated_at") or "无")
    lines = [
        "# dsh-bridge 交接单",
        f"- 工作区 workspace: `{_one_line(ws)}` (key `{workspace_key(ws)}`) | 来源 {source} | {_now()}",
        f"- 模式 mode: `{mode}` | 归属 commander: `{commander}` | enabled: {enabled}",
        f"- 返修 repair_count: {repair_count} | pause_reason: {pause_reason}",
        f"- 上次移交 handoff_at: {handoff_at} | 更新 updated_at: {updated_at}",
    ]
    context = state.get("context")
    if isinstance(context, Mapping):
        for key in sorted(context)[:12]:
            lines.append(f"- {_one_line(str(key))}: {_one_line(redact_text(_one_line(context[key])))}")
    ids = state.get("antigravity_ids")
    if isinstance(ids, Mapping) and ids:
        pairs = ", ".join(f"{_one_line(str(key))}={_one_line(ids[key])}" for key in sorted(ids))
        lines.append("- ag ids: " + pairs)
    lines += _HANDOFF_GUIDE
    if len(lines) > HANDOFF_MAX_LINES:
        lines = lines[: HANDOFF_MAX_LINES - 1] + ["- …（超长已截断，完整数据见 `--format json`）"]
    return "\n".join("\n".join(lines).splitlines()[:HANDOFF_MAX_LINES]) + "\n"


def cmd_handoff(args: argparse.Namespace) -> int:
    ws = normalize_workspace(args.workspace)
    state = _require_enabled(ws)
    source = "readonly"
    if args.to is not None:
        _check_choice(args.to, COMMANDERS, "commander")
        stamp = _now()
        state.update(commander=args.to, handoff_at=stamp)
        _persist(ws, state, stamp)
        source = "written"
    if args.format == "md":
        sys.stdout.write(_render_markdown(ws, state, source))
    else:
        _emit({"ok": True, "source": source, "workspace": ws, "workspace_key": workspace_key(ws),
               "generated_at": _now(), "state": state})
    return 0


def _redact(message: str, secrets: tuple[str, ...]) -> str:
    return " ".join(redact_text(message, secrets).split())[:160]


def _parse_loopback_address(address: str) -> tuple[str, int]:
    raw = address.strip()
    if raw.lower().startswith("http://"):
        raw = raw[len("http://"):]
    if not raw or re.search(r"[@/?#\\\s]", raw):
        raise StateError(
            "ag_invalid_address",
            "address must be host:port without credentials, path, query or fragment",
        )
    match = _BRACKET_PORT.match(raw) or _BARE_V6_PORT.match(raw) or _HOST_PORT.match(raw)
    if not match:
        raise StateError("ag_invalid_address", "address must be a loopback host with a numeric port")
    port = int(match.group(2))
    if not 1 <= port <= 65535:
        raise StateError("ag_invalid_address", "port out of range")
    return match.group(1), port


def _resolve_loopback(host: str) -> str:
    try:
        infos = socket.getaddrinfo(host, 0, type=socket.SOCK_STREAM)
    except OSError:
        raise StateError("ag_invalid_address", "host cannot be resolved") from None
    if not infos:
        raise StateError("ag_invalid_address", "host has no addresses")
    addresses = []
    for info in infos:
        try:
            parsed = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        except ValueError:
            raise StateError("ag_invalid_address", "resolved address is not an IP literal") from None
        if not parsed.is_loopback:
            raise StateError("ag_invalid_address", "all resolved addresses must be loopback")
        addresses.append(parsed)
    ipv4 = [str(item) for item in addresses if item.version == 4]
    return ipv4[0] if ipv4 else str(addresses[0])


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def _fetch_conversations(address: str, csrf: str, timeout: float) -> list[Any]:
    host, port = _parse_loopback_address(address)
    ip = _resolve_loopback(host)
    host_header = f"[{ip}]" if ":" in ip else ip
    request = urllib.request.Request(
        f"http://{host_header}:{port}/product.v1.ConversationService/ListConversations",
        data=json.dumps({"pageSize": 100, "includeArchived": False}).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                 "x-antigravity-csrf-token": csrf, "Host": f"{host_header}:{port}"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            status = getattr(response, "status", None) or response.getcode()
            if not isinstance(status, int) or not 200 <= status < 300:
                raise OSError(f"unexpected HTTP status {status}")
            payload = json.loads(response.read(8 * 1024 * 1024).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        raise OSError(f"HTTP {code}") from None
    except Exception as exc:  # Any transport or decoding failure degrades to a redacted result.
        timed_out = "timed out" in str(exc).lower() or isinstance(exc, TimeoutError)
        kind = "timeout" if timed_out else type(exc).__name__
        raise OSError(f"request failed ({kind})") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("conversations"), list):
        raise OSError("response JSON lacks a conversations list")
    return payload["conversations"]


def _safe_text(value: Any, limit: int, extra_secrets: tuple[str, ...]) -> str:
    if isinstance(value, str):
        raw = value
    elif value is None or isinstance(value, bool):
        raw = ""
    else:
        raw = str(value)
    return _BREAK_CHARS.sub(" ", redact_text(raw, extra_secrets)).strip()[:limit].strip()


def _normalize_conversation(item: Any, extra_secrets: tuple[str, ...]) -> dict[str, str] | None:
    if not isinstance(item, Mapping):
        return None
    meta, state, notes = (item.get(n) if isinstance(item.get(n), Mapping) else {}
                          for n in ("metadata", "state", "annotations"))
    conversation_id = _safe_text(item.get("id") or item.get("conversationId"), 128, extra_secrets)
    if not conversation_id:
        return None
    title = notes.get("title") or meta.get("title") or item.get("title")
    summary = state.get("summary") or item.get("summary")
    return {
        "id": conversation_id,
        "title": _safe_text(title, TEXT_MAX_LEN, extra_secrets),
        "summary": _safe_text(summary, TEXT_MAX_LEN, extra_secrets),
        "runState": _safe_text(state.get("runState") or item.get("runState"), 64, extra_secrets),
        "updateTime": _safe_text(state.get("updateTime") or item.get("updateTime"), 64, extra_secrets),
        "projectId": _safe_text(meta.get("projectId") or item.get("projectId"), 128, extra_secrets),
        "environmentId": _safe_text(
            meta.get("environmentId") or item.get("environmentId"), 128, extra_secrets
        ),
    }


def _recorded_ids(csrf: str) -> dict[str, str]:
    raw_ids = {target: (os.environ.get(env_key) or "").strip()[:128] for env_key, target in AG_ENV_IDS}
    return {name: redact_text(value, (csrf,)) for name, value in raw_ids.items() if value}


def _rollback_index(index_path: Path, previous: bytes | None) -> bool:
    """Restore the prior index bytes, or remove a newly created index; never raises."""
    try:
        if previous is None:
            index_path.unlink(missing_ok=True)
        else:
            _atomic_write_bytes(index_path, previous)
        return True
    except Exception:
        if previous is None:
            return False
        try:
            index_path.write_bytes(previous)
        except Exception:
            return False
        return True


def _write_failed(exc: BaseException, csrf: str, address: str) -> int:
    _emit({
        "ok": False,
        "reason": "ag_write_failed",
        "error": _redact(type(exc).__name__, (csrf, address.strip())),
    })
    return 0


def cmd_sync_ag(args: argparse.Namespace) -> int:
    address = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
    if not address.strip() or not csrf.strip():
        _emit({
            "ok": False,
            "reason": "ag_env_unavailable",
            "error": "Antigravity runtime environment is not injected",
        })
        return 0
    ws = normalize_workspace(args.workspace) if args.workspace else None
    timeout = args.timeout if args.timeout and args.timeout > 0 else DEFAULT_AG_TIMEOUT
    try:
        raw_items = _fetch_conversations(address, csrf, timeout)
    except StateError as exc:
        reason = exc.code if exc.code == "ag_invalid_address" else "ag_env_unavailable"
        _emit({"ok": False, "reason": reason, "error": _redact(exc.message, (csrf, address.strip()))})
        return 0
    except Exception as exc:  # Any transport, mock or decoding failure degrades to a redacted result.
        message = _redact(f"{type(exc).__name__}: {exc}", (csrf, address.strip()))
        _emit({"ok": False, "reason": "ag_request_failed", "error": message})
        return 0
    conversations: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw_items:
        normalized = _normalize_conversation(item, (csrf,))
        if normalized is None or normalized["id"] in seen:
            continue
        seen.add(normalized["id"])
        conversations.append({field: normalized[field] for field in INDEX_FIELDS})
    synced_at = _now()
    key = workspace_key(ws) if ws else None
    index_name = _index_path(ws).name
    index_payload = {
        "version": 2,
        "workspace_key": key,
        "synced_at": synced_at,
        "conversations": conversations,
    }
    result: dict[str, Any] = {
        "ok": True,
        "reason": None,
        "synced_at": synced_at,
        "count": len(conversations),
        "index": index_name,
        "workspace_key": key,
    }
    state, warning = _load_state(ws) if ws else (None, None)
    ids = _recorded_ids(csrf) if ws else {}
    state_target: dict[str, Any] | None = None
    if ws and ids and state is not None and state.get("enabled") is True:
        state["antigravity_ids"] = ids
        state["updated_at"] = synced_at
        state.pop("max_repairs", None)
        state_target = state
    index_path = state_dir() / index_name
    try:
        previous_index = index_path.read_bytes()
    except FileNotFoundError:
        previous_index = None
    except OSError as exc:
        return _write_failed(exc, csrf, address)
    try:
        _validate(index_payload)
        if state_target is not None:
            _validate(state_target)
        atomic_write_json(index_path, index_payload)
    except (OSError, StateError) as exc:
        return _write_failed(exc, csrf, address)
    if state_target is not None:
        try:
            atomic_write_json(_state_path(ws), state_target)
        except (OSError, StateError) as exc:
            rolled_back = _rollback_index(index_path, previous_index)
            _emit({
                "ok": False,
                "reason": "ag_write_failed",
                "index_rolled_back": rolled_back,
                "error": _redact(type(exc).__name__, (csrf, address.strip())),
            })
            return 0
    if state_target is not None:
        result["workspace_ids_recorded"] = sorted(ids)
    elif ws:
        if warning:
            note = warning
        elif ids:
            note = "workspace state not enabled; ids not recorded"
        else:
            note = "no antigravity ids present"
        result["workspace_note"] = note
    _emit(result)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autopilot_state.py",
        description="dsh-bridge dual-mode anti-amnesia state CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def command(
        name: str,
        help_text: str,
        func: Any,
        *,
        workspace_default: str | None = os.getcwd(),
    ) -> argparse.ArgumentParser:
        child = sub.add_parser(name, help=help_text)
        child.add_argument("--workspace", default=workspace_default, help="project root path")
        child.set_defaults(func=func)
        return child

    enable = command("enable", "enable state for a workspace", cmd_enable)
    enable.add_argument("--mode", default=None)
    enable.add_argument("--commander", default=None)
    command("status", "read state without creating files", cmd_status)
    pause = command("pause", "pause with a reason", lambda a: cmd_lifecycle(a, "pause"))
    pause.add_argument("--reason", default=None)
    command("resume", "clear pause_reason", lambda a: cmd_lifecycle(a, "resume"))
    command("disable", "disable state for a workspace", lambda a: cmd_lifecycle(a, "disable"))
    handoff = command("handoff", "export a compact handoff, optionally transfer ownership", cmd_handoff)
    handoff.add_argument("--to", choices=COMMANDERS, default=None)
    handoff.add_argument("--format", choices=("md", "json"), default="json")
    update = command("update", "merge a JSON patch or option fields", cmd_update)
    update.add_argument("--patch", default=None, help="JSON object merged into state")
    for flag, kwargs in (
        ("--mode", {"default": None}),
        ("--commander", {"default": None}),
        ("--repair-count", {"type": int, "default": None}),
        ("--pause-reason", {"default": None}),
    ):
        update.add_argument(flag, **kwargs)
    sub.add_parser(
        "list",
        help="list project states; skip corrupt files with warnings",
    ).set_defaults(func=cmd_list)
    sync = sub.add_parser("sync-ag", help="sync redacted Antigravity conversation metadata")
    sync.add_argument("--workspace", default=None, help="project root path (scoped index)")
    sync.add_argument("--timeout", type=float, default=DEFAULT_AG_TIMEOUT)
    sync.set_defaults(func=cmd_sync_ag)
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
        return int(args.func(args))
    except StateError as exc:
        _emit({"ok": False, "reason": exc.code, "error": exc.message})
        return exc.exit_code
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        if code != 0:
            _emit({"ok": False, "reason": "invalid_arguments", "error": "invalid arguments; run with --help"})
        return code


if __name__ == "__main__":
    raise SystemExit(main())
