#!/usr/bin/env python3
"""Stdio MCP server for the DeepSeek Harness bridge.

Pure Python standard library, zero third-party dependencies. The server exposes
four tools to Antigravity and talks only to the loopback HTTP bridge started by
the DSH plugin. The bridge token is read from ~/.dsh/commander-bridge.json (or
DSH_BRIDGE_CONFIG), is sent only to 127.0.0.1, and is never echoed to the model,
stdout, stderr, or error messages. Any occurrence of the token in bridge output
is redacted as a defense-in-depth measure.

Protocol: JSON-RPC 2.0 over newline-delimited stdio, implementing MCP
initialize, notifications/initialized, ping, tools/list, and tools/call.
"""

from __future__ import annotations

import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

SERVER_NAME = "dsh-bridge"
SERVER_VERSION = "0.1.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
MIN_TIMEOUT_SEC = 0.1
MAX_TIMEOUT_SEC = 86_400.0
DEFAULT_WAIT_TIMEOUT_SEC = 3600.0
HTTP_TIMEOUT_MARGIN_SEC = 30.0
DEFAULT_CONFIG_RELATIVE = (".dsh", "commander-bridge.json")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
REDACTED = "[REDACTED]"


class BridgeConfigError(Exception):
    """Configuration is missing or unsafe. Messages never contain the token."""


class BridgeRequestError(Exception):
    """A failed bridge HTTP call, mapped to an MCP tool result with isError."""

    def __init__(self, code: str, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class RpcError(Exception):
    """A JSON-RPC protocol error (invalid params, unknown method, ...)."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class BridgeConfig:
    host: str
    port: int
    token: str
    path: Path


def _log(message: str) -> None:
    """Diagnostics go to stderr only, and callers must never pass a token."""
    try:
        print(f"dsh-bridge MCP: {message}", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def redact(text: str, token: str | None) -> str:
    """Replace the configured token with a marker if it ever appears."""
    if token:
        return text.replace(token, REDACTED)
    return text


def load_bridge_config(env: Mapping[str, str] | None = None) -> BridgeConfig:
    """Read and validate the bridge config. The token is never placed in errors."""
    environment = os.environ if env is None else env
    override = environment.get("DSH_BRIDGE_CONFIG", "").strip()
    if override:
        path = Path(override).expanduser()
    else:
        path = Path.home().joinpath(*DEFAULT_CONFIG_RELATIVE)

    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError as error:
        raise BridgeConfigError(
            f"Bridge config not found at {path}. Start DeepSeek Harness with the "
            "dsh-bridge plugin once, or set DSH_BRIDGE_CONFIG."
        ) from error
    except UnicodeError as error:
        raise BridgeConfigError(f"Bridge config at {path} is not valid UTF-8") from error
    except OSError as error:
        raise BridgeConfigError(f"Unable to read bridge config at {path}: {error.strerror or 'I/O error'}") from error

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as error:
        raise BridgeConfigError(f"Bridge config at {path} is not valid JSON") from error
    if not isinstance(data, dict):
        raise BridgeConfigError(f"Bridge config at {path} must be a JSON object")

    host = data.get("host")
    if not isinstance(host, str) or host.lower() not in LOOPBACK_HOSTS:
        raise BridgeConfigError(f"Bridge config at {path} must use a loopback host (127.0.0.1)")
    port = data.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise BridgeConfigError(f"Bridge config at {path} must contain an integer port between 1 and 65535")
    token = data.get("token")
    if not isinstance(token, str) or not token:
        raise BridgeConfigError(f"Bridge config at {path} must contain a non-empty token")

    # Connect to IPv4 loopback regardless of whether the file says localhost,
    # because the DSH plugin binds only 127.0.0.1.
    return BridgeConfig(host="127.0.0.1", port=port, token=token, path=path)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect from the local bridge (it could leak the token)."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        raise BridgeRequestError(
            "BRIDGE_PROTOCOL_ERROR",
            "The local DSH bridge attempted an unexpected HTTP redirect; refusing to follow it.",
        )


def _build_opener() -> urllib.request.OpenerDirector:
    # ProxyHandler({}) disables environment HTTP proxies: loopback traffic must
    # never be routed through a third-party proxy.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


_OPENER = _build_opener()


class BridgeClient:
    """Loopback HTTP client with a fixed Authorization header."""

    def __init__(self, config: BridgeConfig) -> None:
        self.config = config

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        url = f"http://127.0.0.1:{self.config.port}{path}"
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self.config.token}",
            "Accept": "application/json",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with _OPENER.open(request, timeout=timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            try:
                error_body = error.read()
            except Exception:
                error_body = b""
            code = f"HTTP_{error.code}"
            try:
                parsed: Any = json.loads(error_body.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict):
                    candidate = parsed.get("error")
                    if isinstance(candidate, str) and candidate:
                        code = candidate
            except Exception:
                pass
            raise BridgeRequestError(
                code,
                f"The local DSH bridge returned HTTP {error.code} ({code}).",
                status=error.code,
            ) from None
        except urllib.error.URLError as error:
            reason = getattr(error, "reason", "connection failed")
            if isinstance(reason, TimeoutError):
                raise BridgeRequestError(
                    "BRIDGE_TIMEOUT",
                    "Timed out waiting for a response from the local DSH bridge.",
                ) from None
            raise BridgeRequestError(
                "BRIDGE_UNAVAILABLE",
                f"Cannot reach the local DSH bridge on 127.0.0.1:{self.config.port}: {reason}. "
                "Is DeepSeek Harness running with the dsh-bridge plugin enabled?",
            ) from None
        except TimeoutError:
            raise BridgeRequestError(
                "BRIDGE_TIMEOUT",
                "Timed out waiting for a response from the local DSH bridge.",
            ) from None
        except OSError as error:
            raise BridgeRequestError(
                "BRIDGE_UNAVAILABLE",
                f"Request to the local DSH bridge failed: {error}",
            ) from None

        try:
            parsed_payload: Any = json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            raise BridgeRequestError(
                "BRIDGE_PROTOCOL_ERROR",
                "The local DSH bridge returned a non-JSON response.",
            ) from None
        if not isinstance(parsed_payload, dict):
            raise BridgeRequestError(
                "BRIDGE_PROTOCOL_ERROR",
                "The local DSH bridge returned a non-object JSON payload.",
            )
        if parsed_payload.get("ok") is not True:
            error_code = parsed_payload.get("error")
            code = error_code if isinstance(error_code, str) and error_code else "BRIDGE_ERROR"
            raise BridgeRequestError(code, f"The local DSH bridge reported an error: {code}.")
        return parsed_payload

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/health", timeout=15.0)

    def list_sessions(self) -> dict[str, Any]:
        return self._request("GET", "/sessions", timeout=15.0)

    def send_task(self, session_id: str, prompt: str) -> dict[str, Any]:
        encoded = urllib.parse.quote(session_id, safe="")
        return self._request(
            "POST",
            f"/sessions/{encoded}/send",
            body={"prompt": prompt},
            timeout=30.0,
        )

    def wait_session(self, session_id: str, timeout_sec: float) -> dict[str, Any]:
        encoded = urllib.parse.quote(session_id, safe="")
        query = urllib.parse.urlencode({"timeout_sec": _format_timeout(timeout_sec)})
        return self._request(
            "GET",
            f"/sessions/{encoded}/wait?{query}",
            timeout=timeout_sec + HTTP_TIMEOUT_MARGIN_SEC,
        )


def _format_timeout(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return format(float(value), ".15g")


def _success_result(payload: Mapping[str, Any], token: str | None) -> dict[str, Any]:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    return {"content": [{"type": "text", "text": redact(text, token)}]}


def _error_result(
    code: str,
    message: str,
    token: str | None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": False, "error": code, "message": redact(message, token)}
    if extra:
        payload.update(extra)
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    return {"content": [{"type": "text", "text": redact(text, token)}], "isError": True}


TOOLS: list[dict[str, Any]] = [
    {
        "name": "dsh_health",
        "description": (
            "Check whether the local DeepSeek Harness bridge is online and authenticated. "
            "Returns {ok, version, pid, uptime_sec}. Never exposes the bridge token."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "dsh_list_sessions",
        "description": (
            "List DeepSeek Harness sessions (id, title, workspace, status, updated_at) so the "
            "caller can choose and bind a target session. Call this before the first task."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "dsh_send_task",
        "description": (
            "Send a task prompt to a specific DeepSeek Harness session. With wait=true (default) "
            "the call blocks until the DSH bridge reports that the turn finished (or times out) "
            "and returns the final assistant message. A timeout is not an error: inspect "
            "completed/timed_out and call dsh_wait_session instead of sending the task again. "
            "If the prompt was accepted but waiting failed, the error result carries "
            "send_accepted=true and turn_id; call dsh_wait_session instead of resending. "
            "The bridge token is never printed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Exact DeepSeek Harness session id chosen from dsh_list_sessions.",
                },
                "prompt": {
                    "type": "string",
                    "description": "The complete task ticket or repair instruction to inject into the session.",
                },
                "wait": {
                    "type": "boolean",
                    "default": True,
                    "description": "If true (default), wait for completion and return the final summary.",
                },
                "timeout_sec": {
                    "type": "number",
                    "default": DEFAULT_WAIT_TIMEOUT_SEC,
                    "minimum": MIN_TIMEOUT_SEC,
                    "maximum": MAX_TIMEOUT_SEC,
                    "description": "Maximum seconds to wait when wait=true (default 3600, max 86400).",
                },
            },
            "required": ["session_id", "prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "dsh_wait_session",
        "description": (
            "Continue waiting for a session that is already running. This never sends a prompt. "
            "Use it after a dsh_send_task timeout (timed_out=true), when a session is busy, or "
            "when a send result has send_accepted=true but waiting failed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "DeepSeek Harness session id to wait on.",
                },
                "timeout_sec": {
                    "type": "number",
                    "default": DEFAULT_WAIT_TIMEOUT_SEC,
                    "minimum": MIN_TIMEOUT_SEC,
                    "maximum": MAX_TIMEOUT_SEC,
                    "description": "Maximum seconds to wait (default 3600, max 86400).",
                },
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
    },
]

TOOL_NAMES = frozenset(tool["name"] for tool in TOOLS)


def _arguments_object(arguments: Any, allowed: frozenset[str]) -> dict[str, Any]:
    if arguments is None:
        return {}
    if not isinstance(arguments, dict):
        raise RpcError(-32602, "Tool arguments must be a JSON object")
    unknown = set(arguments) - set(allowed)
    if unknown:
        raise RpcError(-32602, f"Unknown tool argument(s): {', '.join(sorted(unknown))}")
    return arguments


def _nonempty_string(arguments: Mapping[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise RpcError(-32602, f'"{key}" must be a non-empty string')
    return value


def _timeout_value(arguments: Mapping[str, Any], key: str, default: float) -> float:
    value = arguments.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RpcError(-32602, f'"{key}" must be a number')
    number = float(value)
    if not math.isfinite(number) or not MIN_TIMEOUT_SEC <= number <= MAX_TIMEOUT_SEC:
        raise RpcError(
            -32602,
            f'"{key}" must be between {MIN_TIMEOUT_SEC} and {int(MAX_TIMEOUT_SEC)} seconds',
        )
    return number


def _call_dsh_send_task(arguments: Mapping[str, Any]) -> dict[str, Any]:
    session_id = _nonempty_string(arguments, "session_id")
    prompt = _nonempty_string(arguments, "prompt")
    wait = arguments.get("wait", True)
    if not isinstance(wait, bool):
        raise RpcError(-32602, '"wait" must be a boolean')
    timeout_sec = _timeout_value(arguments, "timeout_sec", DEFAULT_WAIT_TIMEOUT_SEC)

    config = load_bridge_config()
    client = BridgeClient(config)
    try:
        sent = client.send_task(session_id, prompt)
        if not wait:
            return _success_result(sent, config.token)
        try:
            waited = client.wait_session(session_id, timeout_sec)
        except BridgeRequestError as error:
            accepted_turn = sent.get("turn_id")
            extra: dict[str, Any] = {"send_accepted": True, "session_id": session_id}
            if isinstance(accepted_turn, str):
                extra["turn_id"] = accepted_turn
            return _error_result(
                error.code,
                f"The task was already accepted by session '{session_id}' "
                f"(turn_id: {accepted_turn if isinstance(accepted_turn, str) else 'unknown'}), "
                f"but waiting for completion failed: {error.message} "
                "Do not send the task again; call dsh_wait_session with the same session_id "
                "to continue waiting.",
                config.token,
                extra,
            )
        # Keep the send's turn_id for traceability; it is absent from DSH's wait
        # response because DSH 0.4.0-rc.2 prompt only returns {accepted: true}.
        if isinstance(sent.get("turn_id"), str):
            waited = {**waited, "turn_id": sent["turn_id"]}
        return _success_result(waited, config.token)
    except BridgeRequestError as error:
        return _error_result(error.code, error.message, config.token)


def _call_dsh_wait_session(arguments: Mapping[str, Any]) -> dict[str, Any]:
    session_id = _nonempty_string(arguments, "session_id")
    timeout_sec = _timeout_value(arguments, "timeout_sec", DEFAULT_WAIT_TIMEOUT_SEC)
    config = load_bridge_config()
    client = BridgeClient(config)
    try:
        return _success_result(client.wait_session(session_id, timeout_sec), config.token)
    except BridgeRequestError as error:
        return _error_result(error.code, error.message, config.token)


def _call_health() -> dict[str, Any]:
    config = load_bridge_config()
    client = BridgeClient(config)
    try:
        return _success_result(client.health(), config.token)
    except BridgeRequestError as error:
        return _error_result(error.code, error.message, config.token)


def _call_list_sessions() -> dict[str, Any]:
    config = load_bridge_config()
    client = BridgeClient(config)
    try:
        return _success_result(client.list_sessions(), config.token)
    except BridgeRequestError as error:
        return _error_result(error.code, error.message, config.token)


def call_tool(name: str, arguments: Any) -> dict[str, Any]:
    """Validate and execute one tool. Protocol errors raise RpcError."""
    if name not in TOOL_NAMES:
        raise RpcError(-32602, f"Unknown tool: {name}")

    try:
        if name == "dsh_health":
            _arguments_object(arguments, frozenset())
            return _call_health()
        if name == "dsh_list_sessions":
            _arguments_object(arguments, frozenset())
            return _call_list_sessions()
        if name == "dsh_send_task":
            validated = _arguments_object(arguments, frozenset({"session_id", "prompt", "wait", "timeout_sec"}))
            return _call_dsh_send_task(validated)
        if name == "dsh_wait_session":
            validated = _arguments_object(arguments, frozenset({"session_id", "timeout_sec"}))
            return _call_dsh_wait_session(validated)
    except BridgeConfigError as error:
        return _error_result("BRIDGE_CONFIG_ERROR", str(error), None)
    except RpcError:
        raise
    except Exception as error:  # noqa: BLE001 - do not leak internals or a token
        _log(f"unexpected tool error type={type(error).__name__}")
        return _error_result(
            "BRIDGE_CLIENT_ERROR",
            "The DSH bridge client hit an unexpected local error; no task state was changed by this failure decision.",
            None,
        )


def _initialize(params: Any) -> dict[str, Any]:
    if params is not None and not isinstance(params, dict):
        raise RpcError(-32602, "initialize params must be an object")
    requested = params.get("protocolVersion") if isinstance(params, dict) else None
    version = requested if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        "instructions": (
            "dsh-bridge connects Antigravity to a local DeepSeek Harness session. "
            "Call dsh_list_sessions before binding a session. Never ask for or print "
            "the bridge token. Check completed/timed_out/input_required before treating "
            "a task as finished, and stop after at most two automatic repair rounds."
        ),
    }


def _tools_call(params: Any) -> dict[str, Any]:
    if not isinstance(params, dict):
        raise RpcError(-32602, "tools/call params must be an object")
    name = params.get("name")
    if not isinstance(name, str) or not name:
        raise RpcError(-32602, "tools/call requires a tool name")
    arguments = params.get("arguments", {})
    return call_tool(name, arguments)


def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _handle_message(message: Any) -> dict[str, Any] | None:
    if not isinstance(message, dict):
        return _rpc_error(None, -32600, "Invalid Request")
    if message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        raw_id = message.get("id")
        valid_id = isinstance(raw_id, (str, int, float)) and not isinstance(raw_id, bool)
        return _rpc_error(raw_id if valid_id else None, -32600, "Invalid Request")

    has_id = "id" in message
    request_id = message.get("id")
    if has_id and request_id is not None and (isinstance(request_id, bool) or not isinstance(request_id, (str, int, float))):
        return _rpc_error(None, -32600, "Invalid Request")
    method = message["method"]
    assert isinstance(method, str)

    if not has_id or method.startswith("notifications/"):
        # Notifications never receive a response, even if their params are odd.
        return None

    params = message.get("params", {})
    try:
        if method == "initialize":
            result = _initialize(params)
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            result = _tools_call(params)
        else:
            return _rpc_error(request_id, -32601, f"Method not found: {method}")
    except RpcError as error:
        return _rpc_error(request_id, error.code, error.message)
    except Exception as error:  # noqa: BLE001 - protocol boundary: never leak details
        _log(f"unexpected JSON-RPC error type={type(error).__name__}")
        return _rpc_error(request_id, -32603, "Internal error")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _write_message(message: Any) -> None:
    line = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.buffer.write(line.encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def main() -> int:
    """Serve JSON-RPC messages until stdin closes. Only JSON-RPC goes to stdout."""
    try:
        for raw_line in sys.stdin.buffer:
            try:
                line = raw_line.decode("utf-8", errors="replace").strip()
            except (UnicodeError, OSError):
                continue
            if not line:
                continue
            try:
                message: Any = json.loads(line)
            except json.JSONDecodeError:
                try:
                    _write_message(_rpc_error(None, -32700, "Parse error"))
                except (BrokenPipeError, OSError):
                    return 0
                continue

            if isinstance(message, list):
                if not message:
                    responses: Any = _rpc_error(None, -32600, "Invalid Request")
                else:
                    collected = [_handle_message(item) for item in message]
                    responses = [response for response in collected if response is not None]
                    if not responses:
                        continue
            else:
                responses = _handle_message(message)
                if responses is None:
                    continue
            try:
                _write_message(responses)
            except (BrokenPipeError, OSError):
                return 0
    except KeyboardInterrupt:
        return 130
    except OSError:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
