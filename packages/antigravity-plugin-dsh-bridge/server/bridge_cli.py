#!/usr/bin/env python3
"""Fallback CLI for dsh-bridge: call a registered tool, or diagnose DSH/Codex health.

Exit codes: diagnose 0/1; call 0/1/2. The bridge token never appears in output.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, Mapping

try:  # Support both package import and `python server/bridge_cli.py`.
    from . import mcp_server
    from . import codex_bridge
except ImportError:  # pragma: no cover - script execution path
    import mcp_server  # type: ignore[no-redef]
    import codex_bridge  # type: ignore[no-redef]

INVALID_ARGUMENTS = "INVALID_ARGUMENTS"
DAEMON_STATUS_FIELDS = ("running", "pid", "daemon_version", "expected_version", "version_match", "active_turns", "queued_turns")


class _CliUsageError(Exception):
    """Raised instead of letting argparse echo raw argument values to stderr."""


class _CliArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _CliUsageError from None


def _emit(payload: Any, token: str | None = None) -> None:
    print(mcp_server.dump_redacted_json(payload, token, ensure_ascii=True), flush=True)


def _text(result: Mapping[str, Any]) -> str | None:
    content = result.get("content")
    if isinstance(content, list) and content and isinstance(content[0], dict):
        return content[0].get("text") if isinstance(content[0].get("text"), str) else None
    return None


def _payload(result: Mapping[str, Any]) -> dict[str, Any]:
    try:
        parsed = json.loads(_text(result) or "")
    except (ValueError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _parse_arguments(args: argparse.Namespace) -> tuple[dict[str, Any] | None, str | None, str | None]:
    if args.args_json is not None and args.args_file is not None:
        return None, INVALID_ARGUMENTS, "Use either --args or --args-file, not both."
    raw = args.args_json
    if args.args_file is not None:
        try:
            raw = Path(args.args_file).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            return None, INVALID_ARGUMENTS, "Unable to read --args-file."
    try:
        parsed = json.loads("{}" if raw is None else raw)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return None, INVALID_ARGUMENTS, "Tool arguments are not valid JSON."
    if not isinstance(parsed, dict):
        return None, INVALID_ARGUMENTS, "Tool arguments must be a JSON object."
    return parsed, None, None


def _best_effort_token() -> str | None:
    try:
        return mcp_server.load_bridge_config().token
    except Exception:  # noqa: BLE001 - redaction is best effort when config is unavailable
        return mcp_server._read_token_for_redaction()


def _emit_result(result: Mapping[str, Any], token: str | None) -> None:
    text = _text(result)
    if text is None:
        _emit(result, token)
        return
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        print(mcp_server.redact(text, token), flush=True)
        return
    _emit(parsed, token)


def _run_call(args: argparse.Namespace) -> int:
    arguments, code, message = _parse_arguments(args)
    if code is not None:
        _emit({"ok": False, "error": code, "message": message})
        return 2
    token = _best_effort_token()
    try:
        result = mcp_server.invoke_tool(args.tool_name, arguments or {})
    except Exception as error:  # noqa: BLE001 - never leak internals or a token
        _emit({"ok": False, "error": "CLI_INTERNAL_ERROR", "message": f"Unexpected {type(error).__name__}."}, token)
        return 1
    _emit_result(result, token)
    if not result.get("isError"):
        return 0
    return 2 if result.get(mcp_server.LOCAL_TOOL_CALL_ERROR_FLAG) is True else 1


def _config_check() -> tuple[dict[str, Any], mcp_server.BridgeConfig | None]:
    override = os.environ.get("DSH_BRIDGE_CONFIG", "").strip()
    fallback_path = override or "~/.dsh/commander-bridge.json"
    try:
        path = Path(override).expanduser() if override else Path.home() / ".dsh" / "commander-bridge.json"
        exists = path.exists()
    except (RuntimeError, OSError):
        return {"exists": False, "path": fallback_path, "valid": False, "error": "Unable to resolve the bridge config path."}, None
    info: dict[str, Any] = {"exists": exists, "path": str(path), "valid": False, "error": None}
    try:
        config = mcp_server.load_bridge_config()
    except (RuntimeError, OSError):
        info["error"] = "Unable to resolve the bridge config path."
        return info, None
    except mcp_server.BridgeConfigError as error:
        info["error"] = str(error)
        return info, None
    except Exception as error:  # noqa: BLE001 - a probe must never crash diagnose
        info["error"] = f"Unable to validate bridge config ({type(error).__name__})."
        return info, None
    info.update(exists=True, valid=True)
    return info, config


def _probe(name: str) -> dict[str, Any]:
    try:
        result = mcp_server.invoke_tool(name, {})
    except Exception as error:  # noqa: BLE001 - a probe must never crash diagnose
        return {"ok": False, "error": "PROBE_FAILED", "message": f"{name} probe raised {type(error).__name__}."}
    payload = _payload(result)
    if result.get("isError") or payload.get("ok") is not True:
        payload.update(ok=False, error=payload.get("error") or "PROBE_FAILED",
                       message=payload.get("message") or f"{name} probe reported an unhealthy backend.")
        return payload
    return {**payload, "ok": True}


def _hint(config: Mapping[str, Any], dsh: Mapping[str, Any], codex: Mapping[str, Any], healthy: bool, port: int | None) -> str:
    if healthy:
        return "DSH 与 Codex 后端均健康；Antigravity MCP 挂载状态未检查。"
    if not config["valid"]:
        if not config["exists"] and config.get("error") == "Unable to resolve the bridge config path.":
            return "Unable to resolve the DSH bridge config path. Check HOME/USERPROFILE or set DSH_BRIDGE_CONFIG."
        if not config["exists"]:
            return f"DSH bridge config not found at {config['path']}. Start DSH with the dsh-bridge plugin or set DSH_BRIDGE_CONFIG."
        return f"DSH bridge config at {config['path']} is invalid: {config['error']}"
    if dsh.get("ok") is not True:
        code = str(dsh.get("error", ""))
        if code in {"UNAUTHORIZED", "HTTP_401"} or "HTTP 401" in str(dsh.get("message", "")):
            return "DSH bridge rejected authentication (HTTP 401): the configured token is stale or wrong."
        if code == "BRIDGE_UNAVAILABLE":
            return f"DSH bridge port is unreachable at 127.0.0.1:{port}: start or restart DeepSeek Harness with the dsh-bridge plugin and check the configured port."
        return f"DSH health check failed ({code or 'unknown error'}): {dsh.get('message', '')}"
    if str(codex.get("error", "")) == "CODEX_NOT_FOUND":
        return "Codex CLI missing: install Codex, add it to PATH, or set DSH_BRIDGE_CODEX_BIN."
    return f"Codex health check failed ({codex.get('error') or 'unknown error'}): {codex.get('message', '')}"


def _daemon_status() -> dict[str, Any]:
    """Best-effort daemon summary for diagnose; never raises and never carries a token."""
    try:
        status = codex_bridge.CodexBridge().get_daemon_status()
        if not isinstance(status, dict):
            return {"running": False, "error": "DAEMON_STATUS_UNAVAILABLE"}
        # Field whitelist: even a misbehaving status provider can never smuggle a token into diagnose.
        summary = {key: status.get(key) for key in DAEMON_STATUS_FIELDS}
        summary["running"] = status.get("running") is True
        if isinstance(status.get("error"), str) and status.get("error"):
            summary["error"] = status["error"]
        return summary
    except Exception as error:  # noqa: BLE001 - a probe must never crash diagnose
        return {"running": False, "error": f"DAEMON_STATUS_FAILED:{type(error).__name__}"}


def diagnose() -> tuple[dict[str, Any], str | None]:
    config, bridge = _config_check()
    dsh, codex = _probe("dsh_health"), _probe("codex_health")
    daemon = _daemon_status()
    dsh_healthy = bool(config["valid"]) and dsh.get("ok") is True
    codex_healthy = codex.get("ok") is True
    healthy = dsh_healthy and codex_healthy
    return {
        "ok": healthy, "dsh_config": config, "dsh_health": dsh, "codex_health": codex,
        "dsh_healthy": dsh_healthy, "codex_healthy": codex_healthy,
        "codex_daemon": daemon,
        "hint": _hint(config, dsh, codex, healthy, bridge.port if bridge else None),
    }, bridge.token if bridge else mcp_server._read_token_for_redaction()


def build_parser() -> argparse.ArgumentParser:
    parser = _CliArgumentParser(prog="bridge_cli.py", description="Fallback CLI for the dsh-bridge MCP server.")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_CliArgumentParser)
    sub.add_parser("diagnose", help="Probe dsh_config, dsh_health, and codex_health.")
    call = sub.add_parser("call", help="Call one registered dsh_* or codex_* tool.")
    call.add_argument("tool_name")
    call.add_argument("--args", dest="args_json", default=None, help="JSON object arguments (default {}).")
    call.add_argument("--args-file", dest="args_file", default=None, help="UTF-8 JSON file (not with --args).")
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except _CliUsageError:
        _emit({"ok": False, "error": INVALID_ARGUMENTS, "message": "Invalid command line arguments."})
        return 2
    if args.command == "call":
        return _run_call(args)
    document, token = diagnose()
    _emit(document, token)
    return 0 if document["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
