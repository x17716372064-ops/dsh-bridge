#!/usr/bin/env python3
"""Stdio MCP server for the DeepSeek Harness bridge.

Pure Python standard library, zero third-party dependencies. The server exposes
workspace/session discovery, session creation, persistent binding, sending, and
waiting tools to Antigravity. Tool calls run on a ThreadPoolExecutor and write
JSON-RPC responses under a stdout lock, so one bounded wait cannot block other
tool calls.

The bridge token is read from ~/.dsh/commander-bridge.json (or
DSH_BRIDGE_CONFIG), is sent only to 127.0.0.1, and is never echoed to the model,
stdout, stderr, or error messages. Any occurrence of the token in bridge output
is redacted as a defense-in-depth measure.

Protocol: JSON-RPC 2.0 over newline-delimited stdio, implementing MCP
initialize, notifications/initialized, ping, tools/list, and tools/call.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

try:  # Support both package import and `python server/mcp_server.py`.
    from . import codex_bridge
except ImportError:  # pragma: no cover - script execution path
    import codex_bridge  # type: ignore[no-redef]

SERVER_NAME = "dsh-bridge"
SERVER_VERSION = "0.4.1"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
MIN_TIMEOUT_SEC = 0.1
MAX_TIMEOUT_SEC = 86_400.0
MAX_TOOL_WAIT_TIMEOUT_SEC = 120.0
DEFAULT_TOOL_WAIT_TIMEOUT_SEC = 120.0
DEFAULT_WAIT_CLI_TIMEOUT_SEC = 3600.0
WAIT_CLI_SEGMENT_SEC = 120.0
MAX_WORKERS = 16
HTTP_TIMEOUT_MARGIN_SEC = 30.0
DEFAULT_CONFIG_RELATIVE = (".dsh", "commander-bridge.json")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
REDACTED = "[REDACTED]"
TRANSIENT_RETRY_BACKOFFS = (0.25, 0.6)
INVALID_TOOL_CALL_CODE = "INVALID_TOOL_CALL"
LOCAL_TOOL_CALL_ERROR_FLAG = "localError"

# Serializes JSON-RPC line writes from concurrent tool workers and the reader
# thread. Logging uses stderr only and never shares this lock.
_STDOUT_LOCK = threading.Lock()


class BridgeConfigError(Exception):
    """Configuration is missing or unsafe. Messages never contain the token."""


class BridgeRequestError(Exception):
    """A failed bridge HTTP call, mapped to an MCP tool result with isError."""

    def __init__(
        self,
        code: str,
        message: str,
        status: int | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.payload: dict[str, Any] = dict(payload) if payload is not None else {}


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


def redact_json_value(value: Any, token: str | None) -> Any:
    """Recursively redact raw string values before JSON serialization."""
    if not token:
        return value
    if isinstance(value, str):
        return value.replace(token, REDACTED)
    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            safe_key = key.replace(token, REDACTED) if isinstance(key, str) else key
            redacted[safe_key] = redact_json_value(item, token)
        return redacted
    if isinstance(value, (list, tuple)):
        return [redact_json_value(item, token) for item in value]
    return value


def dump_redacted_json(payload: Any, token: str | None, *, ensure_ascii: bool = False) -> str:
    """Serialize payload after redacting its raw string values.

    Redaction must happen before json.dumps: a token containing quotes or
    backslashes is escaped in serialized JSON and would evade text replacement.
    """
    return json.dumps(redact_json_value(payload, token), ensure_ascii=ensure_ascii, indent=2)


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


def _read_token_for_redaction(env: Mapping[str, str] | None = None) -> str | None:
    """Read only the token, ignoring other config validation failures.

    Used for redaction when load_bridge_config rejects the file (for example,
    an invalid port). A missing or unreadable file simply yields no token.
    """
    try:
        environment = os.environ if env is None else env
        override = environment.get("DSH_BRIDGE_CONFIG", "").strip()
        path = Path(override).expanduser() if override else Path.home().joinpath(*DEFAULT_CONFIG_RELATIVE)
        data = json.loads(path.read_text(encoding="utf-8"))
        token = data.get("token") if isinstance(data, dict) else None
        return token if isinstance(token, str) and token else None
    except Exception:
        return None


def _redaction_token() -> str | None:
    """Best-effort token for redacting tool output that may echo bridge data."""
    try:
        return load_bridge_config().token
    except Exception:
        return _read_token_for_redaction()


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


def _is_retryable_request(method: str, path: str) -> bool:
    if method != "GET":
        return False
    endpoint = urllib.parse.urlsplit(path).path
    return endpoint != "/wait" and not endpoint.endswith("/wait")


def _is_transient_connection_error(error: BaseException) -> bool:
    if isinstance(error, urllib.error.HTTPError):
        return False
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    return isinstance(
        reason,
        (
            http.client.RemoteDisconnected,
            ConnectionRefusedError,
            ConnectionResetError,
            ConnectionAbortedError,
            BrokenPipeError,
        ),
    )


def _open_with_retries(
    request: urllib.request.Request, timeout: float, backoffs: tuple[float, ...]
) -> bytes:
    attempt = 0
    while True:
        try:
            with _OPENER.open(request, timeout=timeout) as response:
                return response.read()
        except (urllib.error.URLError, OSError) as error:
            if attempt >= len(backoffs) or not _is_transient_connection_error(error):
                raise
            time.sleep(backoffs[attempt])
            attempt += 1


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
        # GETs may ride out a short DSH restart; POST/PUT/DELETE and /wait must not retry.
        backoffs = TRANSIENT_RETRY_BACKOFFS if _is_retryable_request(method, path) else ()
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            raw = _open_with_retries(request, timeout, backoffs)
        except urllib.error.HTTPError as error:
            try:
                error_body = error.read()
            except Exception:
                error_body = b""
            code = f"HTTP_{error.code}"
            parsed_error: Any = None
            try:
                parsed_error = json.loads(error_body.decode("utf-8", errors="replace"))
                if isinstance(parsed_error, dict):
                    candidate = parsed_error.get("error")
                    if isinstance(candidate, str) and candidate:
                        code = candidate
            except Exception:
                pass
            raise BridgeRequestError(
                code,
                f"The local DSH bridge returned HTTP {error.code} ({code}).",
                status=error.code,
                payload=parsed_error if isinstance(parsed_error, dict) else None,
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
            raise BridgeRequestError(
                code,
                f"The local DSH bridge reported an error: {code}.",
                payload=parsed_payload,
            )
        return parsed_payload

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/health", timeout=15.0)

    def list_workspaces(self) -> dict[str, Any]:
        return self._request("GET", "/workspaces", timeout=15.0)

    def list_models(self) -> dict[str, Any]:
        return self._request("GET", "/models", timeout=15.0)

    def list_sessions(self, workspace: str | None = None) -> dict[str, Any]:
        path = "/sessions"
        if workspace is not None:
            path += "?" + urllib.parse.urlencode({"workspace": workspace})
        return self._request("GET", path, timeout=15.0)

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        """Read one session row via the list endpoint, or None when it is gone."""
        payload = self.list_sessions()
        sessions = payload.get("sessions")
        if not isinstance(sessions, list):
            return None
        for session in sessions:
            if isinstance(session, dict) and session.get("id") == session_id:
                return session
        return None

    def create_session(
        self,
        workspace: str,
        title: str | None = None,
        *,
        model: str | None = None,
        provider: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"workspace": workspace}
        if title is not None:
            body["title"] = title
        if model is not None:
            body["model"] = model
        if provider is not None:
            body["provider"] = provider
        if reasoning_effort is not None:
            body["reasoning_effort"] = reasoning_effort
        return self._request("POST", "/sessions", body=body, timeout=30.0)

    def get_binding(self) -> dict[str, Any]:
        return self._request("GET", "/binding", timeout=15.0)

    def bind_session(self, session_id: str, workspace: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"session_id": session_id}
        if workspace is not None:
            body["workspace"] = workspace
        return self._request("PUT", "/binding", body=body, timeout=15.0)

    def set_session_model(
        self,
        session_id: str,
        model: str,
        provider: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        encoded = urllib.parse.quote(session_id, safe="")
        body: dict[str, Any] = {"model": model}
        if provider is not None:
            body["provider"] = provider
        if reasoning_effort is not None:
            body["reasoning_effort"] = reasoning_effort
        return self._request("PUT", f"/sessions/{encoded}/model", body=body, timeout=30.0)

    def delete_session(self, session_id: str) -> dict[str, Any]:
        encoded = urllib.parse.quote(session_id, safe="")
        return self._request("DELETE", f"/sessions/{encoded}", timeout=30.0)

    def cleanup_sessions(
        self,
        dry_run: bool = True,
        workspace: str | None = None,
        confirmed_session_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"dry_run": dry_run}
        if workspace is not None:
            body["workspace"] = workspace
        if confirmed_session_ids is not None:
            body["confirmed_session_ids"] = list(confirmed_session_ids)
        # A real sweep can delete many sessions one by one; allow more time than
        # a single DELETE request.
        return self._request("POST", "/sessions/cleanup", body=body, timeout=120.0)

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
    return {"content": [{"type": "text", "text": dump_redacted_json(payload, token)}]}


def _error_result(
    code: str,
    message: str,
    token: str | None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": False, "error": code, "message": message}
    if extra:
        payload.update(extra)
    return {"content": [{"type": "text", "text": dump_redacted_json(payload, token)}], "isError": True}


TOOLS: list[dict[str, Any]] = [
    {
        "name": "dsh_health",
        "description": (
            "Check whether the local DeepSeek Harness bridge is online and authenticated. "
            "Returns {ok, version, pid, port, uptime_sec}. Never exposes the bridge token."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "dsh_list_models",
        "description": (
            "List only the models currently configured and available in DeepSeek Harness. "
            "Returns desensitized metadata: id, name, provider, provider_name, reasoning_efforts, "
            "default_reasoning_effort, and is_default. Use a returned id (and only a returned reasoning "
            "effort id) for dsh_create_session or dsh_set_session_model; never invent model ids. "
            "When the same model id appears under several providers, pass the returned provider to "
            "disambiguate it."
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
            "List DeepSeek Harness sessions (id, title, workspace, status, updated_at, model, "
            "model_provider, reasoning_effort, current_task_preview), optionally filtered to one exact "
            "workspace/project. Use dsh_list_workspaces first when choosing a project."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {
                    "type": "string",
                    "description": "Optional exact project directory path (normalized by the bridge).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "dsh_list_workspaces",
        "description": (
            "Aggregate existing DeepSeek Harness projects: path, name, session_count, running_count, "
            "and last_updated_at. Windows path variants are deduplicated by the bridge. Use a returned "
            "path as the workspace argument for dsh_list_sessions or dsh_create_session."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "dsh_create_session",
        "description": (
            "Create a new session inside an existing project directory, optionally with a custom title. "
            "model, optional provider, and reasoning_effort must come from dsh_list_models; provider "
            "disambiguates a model id offered by several providers and requires model, while "
            "reasoning_effort requires model and must be a reasoning effort that model advertises. "
            "With bind=true (default), persist it as the default session binding. An existing directory "
            "that is not yet registered as a DSH workspace may be registered on first use. If creation "
            "succeeds but setting the model or binding fails, the error carries session_created=true and "
            "session_id; do not create it again, call dsh_set_session_model or dsh_bind_session instead."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {
                    "type": "string",
                    "description": "Existing project directory path (normally from dsh_list_workspaces).",
                },
                "title": {
                    "type": "string",
                    "description": "Optional custom session title.",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model id from dsh_list_models.",
                },
                "provider": {
                    "type": "string",
                    "description": (
                        "Optional provider id from dsh_list_models; use it with model when the same "
                        "model id exists under more than one provider."
                    ),
                },
                "reasoning_effort": {
                    "type": "string",
                    "description": "Optional reasoning effort id advertised by the selected model.",
                },
                "bind": {
                    "type": "boolean",
                    "default": True,
                    "description": "Persist the new session as the default binding (default true).",
                },
            },
            "required": ["workspace"],
            "additionalProperties": False,
        },
    },
    {
        "name": "dsh_get_binding",
        "description": (
            "Read the persistent default binding: {ok, default_workspace, default_session_id}. "
            "A null default_session_id means no session is bound."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "dsh_bind_session",
        "description": (
            "Manually bind a session as the default target and persist default_workspace/default_session_id "
            "in the local bridge config. The bridge verifies the session exists and derives its workspace "
            "when workspace is omitted; a supplied workspace must match the session."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "DeepSeek Harness session id to bind.",
                },
                "workspace": {
                    "type": "string",
                    "description": "Optional project path; must match the session when supplied.",
                },
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "dsh_set_session_model",
        "description": (
            "Switch the model of an idle session, or of the bound default session when session_id is "
            "omitted. model, optional provider, and reasoning_effort must come from dsh_list_models; "
            "provider disambiguates a model id offered by several providers and requires model, while "
            "reasoning_effort is optional. This never sends a prompt. A running session returns "
            "SESSION_BUSY and an unknown model returns MODEL_NOT_FOUND."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Optional target session id; omitted means use the bound default session.",
                },
                "model": {
                    "type": "string",
                    "description": "Model id from dsh_list_models.",
                },
                "provider": {
                    "type": "string",
                    "description": (
                        "Optional provider id from dsh_list_models; use it with model when the same "
                        "model id exists under more than one provider."
                    ),
                },
                "reasoning_effort": {
                    "type": "string",
                    "description": "Optional reasoning effort id advertised by the selected model.",
                },
            },
            "required": ["model"],
            "additionalProperties": False,
        },
    },
    {
        "name": "dsh_delete_session",
        "description": (
            "Permanently delete an idle session that is not the current default binding, using DSH's "
            "native workspace deletion. This also deletes the session's owned subagent tree when DSH "
            "supports it. session_id is required: this tool never targets the binding. A running "
            "session returns SESSION_BUSY, the bound session returns SESSION_BOUND, an unknown session "
            "returns SESSION_NOT_FOUND, and a runtime without native deletion returns "
            "SESSION_DELETE_UNSUPPORTED. Confirm the session is no longer needed first; deletion cannot "
            "be undone."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Id of the idle, non-bound session to delete permanently.",
                },
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "dsh_cleanup_sessions",
        "description": (
            "Preview or run batch cleanup of stale DSH sessions that were created or explicitly bound "
            "through the bridge. cleanup_sessions deletes only managed sessions that are idle, not the "
            "current default binding, and both beyond the per-workspace keep count and older than the "
            "maximum idle age. The persisted DSH auto-cleanup policy defaults to enabled=true, "
            "keep_per_workspace=3, max_age_days=7, interval_minutes=60: per workspace the newest "
            "managed sessions (by updated_at) are kept, and an older session is only deleted when it "
            "is both beyond keep_per_workspace and idle for at least max_age_days. Unmanaged sessions, "
            "the bound default session, and running sessions are never deleted. dry_run defaults to "
            "true: it returns candidates without deleting anything. Pass dry_run=false to delete, only "
            "after confirming the candidates are no longer needed AND pass confirmed_session_ids from "
            "that preview: it is REQUIRED when dry_run=false (an empty array is valid and deletes "
            "nothing). Deletion is limited to the intersection of confirmed ids with sessions that are "
            "still eligible. Deletion cannot be undone. Manual "
            "calls run even when the automatic-cleanup policy is disabled. Optionally pass workspace "
            "to restrict cleanup to one exact project. Returns {ok, dry_run, skipped_disabled, policy, "
            "candidates, deleted_session_ids, skipped, errors, unsupported, ran_at}; unsupported=true "
            "means the runtime has no native session deletion and the sweep stopped at that point; "
            "inspect deleted_session_ids for deletions already completed in that call. Use "
            "dsh_delete_session for one explicitly chosen session."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run": {
                    "type": "boolean",
                    "default": True,
                    "description": "If true (default), report candidates without deleting; set false to delete.",
                },
                "workspace": {
                    "type": "string",
                    "description": "Optional exact project directory path; restricts cleanup to that workspace.",
                },
                "confirmed_session_ids": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "uniqueItems": True,
                    "description": (
                        "Required when dry_run=false. Session ids from a prior dry-run preview; only "
                        "these ids are considered, intersected with sessions that are still eligible. "
                        "Pass [] to confirm an empty cleanup that deletes nothing."
                    ),
                },
            },
            "allOf": [
                {
                    "if": {
                        "properties": {"dry_run": {"const": False}},
                        "required": ["dry_run"],
                    },
                    "then": {"required": ["confirmed_session_ids"]},
                }
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "dsh_send_task",
        "description": (
            "Send a task prompt to a session, or to the bound session when session_id is omitted. "
            "By default wait=false: it returns immediately with turn_id so Antigravity can start the "
            "background wait_cli.py. wait=true is still accepted but is bounded to a single wait of at "
            "most 120 seconds. A timeout is not an error: inspect completed/timed_out and continue with "
            "dsh_wait_session or wait_cli.py, never by resending the task. If the prompt was accepted "
            "but waiting failed, the error result carries send_accepted=true and turn_id. The bridge "
            "token is never printed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Optional target session id; omitted means use the bound default session.",
                },
                "prompt": {
                    "type": "string",
                    "description": "The complete task ticket or repair instruction to inject into the session.",
                },
                "wait": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, block for one bounded wait (max 120s) and return the summary; default false.",
                },
                "timeout_sec": {
                    "type": "number",
                    "default": DEFAULT_TOOL_WAIT_TIMEOUT_SEC,
                    "minimum": MIN_TIMEOUT_SEC,
                    "maximum": MAX_TOOL_WAIT_TIMEOUT_SEC,
                    "description": "Maximum seconds to wait when wait=true (default 120, hard max 120).",
                },
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "dsh_wait_session",
        "description": (
            "Continue waiting for a session that is already running, or for the bound session when "
            "session_id is omitted. This never sends a prompt. One call is a single bounded wait of at "
            "most 120 seconds; use wait_cli.py as a native background task for longer waits. Use it "
            "after timed_out=true, when a session is busy, or when a send result has send_accepted=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Optional session id; omitted means use the bound default session.",
                },
                "timeout_sec": {
                    "type": "number",
                    "default": DEFAULT_TOOL_WAIT_TIMEOUT_SEC,
                    "minimum": MIN_TIMEOUT_SEC,
                    "maximum": MAX_TOOL_WAIT_TIMEOUT_SEC,
                    "description": "Maximum seconds for this one wait (default 120, hard max 120).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_health",
        "description": (
            "Check whether the local Codex CLI backend is usable. Runs 'codex --version' and reports "
            "whether the Codex state database is readable. Returns {ok, version, codex_home, db_readable}; "
            "ok=false carries error/message for version failures, and a missing executable is a tool "
            "error CODEX_NOT_FOUND. Never exposes credentials."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_list_models",
        "description": (
            "List only the models currently configured in the local Codex catalog (config.toml "
            "model_catalog_json or the model-catalogs directory). Returns desensitized metadata: id, "
            "name, provider, provider_name, reasoning_efforts, default_reasoning_effort, and is_default. "
            "Use a returned id (and only a returned reasoning effort id) for codex_create_session or "
            "codex_set_session_model; never invent model ids. When the same model id appears under "
            "several providers, pass the returned provider to disambiguate it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_list_sessions",
        "description": (
            "List Codex sessions (id, title, workspace, status, updated_at, model, model_provider, "
            "reasoning_effort, sandbox_mode, current_task_preview, token_usage), optionally filtered to "
            "one exact workspace/project. Soft-archived sessions are hidden by default; pass "
            "include_archived=true to include them with an archived boolean field."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {
                    "type": "string",
                    "description": "Optional exact project directory path (normalized by the bridge).",
                },
                "include_archived": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, include soft-archived sessions with an archived boolean field.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_list_workspaces",
        "description": (
            "Aggregate Codex projects discovered from sessions: path, name, session_count, "
            "running_count, and last_updated_at. Windows path variants are deduplicated by the bridge. "
            "Use a returned path as the workspace argument for codex_list_sessions or "
            "codex_create_session."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_create_session",
        "description": (
            "Create a new named Codex session inside an existing project directory, optionally with a "
            "custom title (when omitted, 'Codex <workspace folder name>' is used). The session is held "
            "locally as a pending bridge session until its first task. model, optional provider, and "
            "reasoning_effort must come from codex_list_models; provider requires model, while "
            "reasoning_effort requires model and must be an effort that model advertises. sandbox_mode "
            "defaults to 'read-only' and may be 'read-only', 'workspace-write', or "
            "'danger-full-access'; use read-only for review sessions. With bind=true (default), persist "
            "it as the default binding. CodexBridge needs no interactive CLI bootstrap here, so no "
            "partial-creation recovery call is required; the session and binding are persisted atomically."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {
                    "type": "string",
                    "description": "Existing project directory path (normally from codex_list_workspaces).",
                },
                "title": {
                    "type": "string",
                    "description": "Optional custom session title.",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model id from codex_list_models.",
                },
                "provider": {
                    "type": "string",
                    "description": (
                        "Optional provider id from codex_list_models; use it with model when the same "
                        "model id exists under more than one provider."
                    ),
                },
                "reasoning_effort": {
                    "type": "string",
                    "description": "Optional reasoning effort id advertised by the selected model.",
                },
                "sandbox_mode": {
                    "type": "string",
                    "enum": list(codex_bridge.SANDBOX_MODES),
                    "default": codex_bridge.DEFAULT_SANDBOX_MODE,
                    "description": (
                        "Codex sandbox for this session (default read-only). Use read-only for review "
                        "sessions, workspace-write for construction, and danger-full-access only when "
                        "the human explicitly authorizes it."
                    ),
                },
                "bind": {
                    "type": "boolean",
                    "default": True,
                    "description": "Persist the new session as the default binding (default true).",
                },
            },
            "required": ["workspace"],
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_get_binding",
        "description": (
            "Read the persistent Codex default binding: {ok, default_workspace, default_session_id}. "
            "A null default_session_id means no session is bound."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_bind_session",
        "description": (
            "Manually bind a Codex session as the default target and persist default_workspace/default_session_id "
            "in the local Codex bridge state. The bridge verifies the session exists in Codex's database or "
            "pending state and derives its workspace when workspace is omitted; a supplied workspace must "
            "match the session."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Codex session id to bind.",
                },
                "workspace": {
                    "type": "string",
                    "description": "Optional project path; must match the session when supplied.",
                },
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_set_session_model",
        "description": (
            "Switch the model of an idle Codex session, or of the bound default session when session_id is "
            "omitted. model, optional provider, and reasoning_effort must come from codex_list_models; "
            "provider requires model, while reasoning_effort is optional. The override is applied on the "
            "next turn and never edits config.toml. This never sends a prompt. A running session returns "
            "SESSION_BUSY and an unknown model returns MODEL_NOT_FOUND."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Optional target session id; omitted means use the bound default session.",
                },
                "model": {
                    "type": "string",
                    "description": "Model id from codex_list_models.",
                },
                "provider": {
                    "type": "string",
                    "description": (
                        "Optional provider id from codex_list_models; use it with model when the same "
                        "model id exists under more than one provider."
                    ),
                },
                "reasoning_effort": {
                    "type": "string",
                    "description": "Optional reasoning effort id advertised by the selected model.",
                },
            },
            "required": ["model"],
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_delete_session",
        "description": (
            "Permanently delete an idle Codex session that is not the current default binding, using "
            "'codex delete' for sessions that codex knows about. session_id is required: this tool never "
            "targets the binding. A running session returns SESSION_BUSY, the bound session returns "
            "SESSION_BOUND, an unknown session returns SESSION_NOT_FOUND, and a CLI without native delete "
            "returns SESSION_DELETE_UNSUPPORTED. Confirm the session is no longer needed first; deletion "
            "cannot be undone."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Id of the idle, non-bound session to delete permanently.",
                },
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_send_task",
        "description": (
            "Send a task prompt to a Codex session, or to the bound session when session_id is omitted. "
            "By default wait=false: it returns immediately with turn_id so Antigravity can start the "
            "background wait_cli.py --backend codex. wait=true is still accepted but is bounded to a "
            "single wait of at most 120 seconds. A timeout is not an error: inspect completed/timed_out "
            "and continue with codex_wait_session or wait_cli.py, never by resending the task. If the "
            "prompt was accepted but waiting failed, the error result carries send_accepted=true and "
            "turn_id. New sessions are executed with exec and resumed sessions with exec resume, so the "
            "Codex session cache is reused."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Optional target session id; omitted means use the bound default session.",
                },
                "prompt": {
                    "type": "string",
                    "description": "The complete task ticket or repair instruction to inject into the session.",
                },
                "wait": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, block for one bounded wait (max 120s) and return the summary; default false.",
                },
                "timeout_sec": {
                    "type": "number",
                    "default": DEFAULT_TOOL_WAIT_TIMEOUT_SEC,
                    "minimum": MIN_TIMEOUT_SEC,
                    "maximum": MAX_TOOL_WAIT_TIMEOUT_SEC,
                    "description": "Maximum seconds to wait when wait=true (default 120, hard max 120).",
                },
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_get_provider_policy",
        "description": (
            "Read the persistent Codex provider policy {primary_provider, fallback_provider}. "
            "primary_provider defaults to 'codex'; fallback_provider is null unless chosen from "
            "codex_list_models. An explicit quota/usage-limit failure on the primary retries once on "
            "fallback_provider and reports provider_fallback {from_provider, to_provider, reason}."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_set_provider_policy",
        "description": (
            "Update the persistent Codex provider policy. primary_provider and fallback_provider must "
            "be provider ids from the live codex_list_models catalog; fallback_provider null or empty "
            "clears it and must differ from primary_provider. Omitted fields keep their value. "
            "Returns {ok, primary_provider, fallback_provider}."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "primary_provider": {
                    "type": "string",
                    "description": "Optional provider id from codex_list_models to use as the primary channel.",
                },
                "fallback_provider": {
                    "type": ["string", "null"],
                    "description": "Optional provider id from codex_list_models to fall back to on explicit quota exhaustion; null or empty clears it.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_cleanup_sessions",
        "description": (
            "Preview or run cleanup of bridge-managed Codex sessions. Per normalized workspace the newest "
            "keep_per_workspace managed sessions are retained (default 3). dry_run defaults to true and "
            "reports candidates without changing state. With dry_run=false and hard_delete=false (default) "
            "eligible candidates are soft-archived: hidden from codex_list_sessions unless include_archived "
            "is true, and recoverable. With dry_run=false and hard_delete=true the bridge record is removed. "
            "Running sessions, active workers, the default binding, sessions updated within min_age_sec "
            "(default 60s) and already archived sessions are never archived or deleted. Returns {ok, "
            "dry_run, keep_per_workspace, hard_delete, candidates, archived_ids, deleted_ids, skipped}."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {
                    "type": "string",
                    "description": "Optional exact project directory path; restricts cleanup to that workspace.",
                },
                "keep_per_workspace": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 1000,
                    "default": 3,
                    "description": "How many newest managed sessions to retain per workspace (default 3).",
                },
                "dry_run": {
                    "type": "boolean",
                    "default": True,
                    "description": "If true (default), report candidates without archiving or deleting.",
                },
                "hard_delete": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true with dry_run=false, remove the bridge record instead of archiving.",
                },
                "min_age_sec": {
                    "type": "number",
                    "minimum": 0,
                    "default": 60,
                    "description": "Minimum seconds since a session was last updated before cleanup may touch it (default 60).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "codex_wait_session",
        "description": (
            "Continue waiting for a Codex session that is already running, or for the bound session when "
            "session_id is omitted. This never sends a prompt. One call is a single bounded wait of at "
            "most 120 seconds; use wait_cli.py --backend codex as a native background task for longer "
            "waits. Use it after timed_out=true, when a session is busy, or when a send result has "
            "send_accepted=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Optional session id; omitted means use the bound default session.",
                },
                "timeout_sec": {
                    "type": "number",
                    "default": DEFAULT_TOOL_WAIT_TIMEOUT_SEC,
                    "minimum": MIN_TIMEOUT_SEC,
                    "maximum": MAX_TOOL_WAIT_TIMEOUT_SEC,
                    "description": "Maximum seconds for this one wait (default 120, hard max 120).",
                },
            },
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


def _optional_nonempty_string(arguments: Mapping[str, Any], key: str) -> str | None:
    value = arguments.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise RpcError(-32602, f'"{key}" must be a non-empty string')
    return value


def _model_selection_fields(
    arguments: Mapping[str, Any], *, required: bool
) -> tuple[str | None, str | None, str | None]:
    model = _nonempty_string(arguments, "model") if required else _optional_nonempty_string(arguments, "model")
    provider = _optional_nonempty_string(arguments, "provider")
    reasoning_effort = _optional_nonempty_string(arguments, "reasoning_effort")
    if model is None and reasoning_effort is not None:
        raise RpcError(-32602, '"reasoning_effort" requires "model"')
    if model is None and provider is not None:
        raise RpcError(-32602, '"provider" requires "model"')
    return model, provider, reasoning_effort


def _timeout_value(
    arguments: Mapping[str, Any],
    key: str,
    default: float,
    maximum: float = MAX_TOOL_WAIT_TIMEOUT_SEC,
) -> float:
    value = arguments.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RpcError(-32602, f'"{key}" must be a number')
    number = float(value)
    if not math.isfinite(number) or not MIN_TIMEOUT_SEC <= number <= maximum:
        raise RpcError(
            -32602,
            f'"{key}" must be between {MIN_TIMEOUT_SEC} and {int(maximum)} seconds',
        )
    return number


def _non_negative_number(arguments: Mapping[str, Any], key: str, default: float) -> float:
    value = arguments.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RpcError(-32602, f'"{key}" must be a non-negative finite number')
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise RpcError(-32602, f'"{key}" must be a non-negative finite number')
    return number


NO_BOUND_SESSION_MESSAGE = (
    "No session_id was supplied and no default session is bound. "
    "Call dsh_list_workspaces then dsh_list_sessions, create or bind a session, and retry."
)


def _bound_session_id(client: BridgeClient) -> str | None:
    binding = client.get_binding()
    value = binding.get("default_session_id")
    return value if isinstance(value, str) and value.strip() else None


def _resolve_session_argument(arguments: Mapping[str, Any], client: BridgeClient) -> str | None:
    raw = arguments.get("session_id")
    if raw is None:
        return _bound_session_id(client)
    if not isinstance(raw, str) or not raw.strip():
        raise RpcError(-32602, '"session_id" must be a non-empty string')
    return raw


def _call_dsh_send_task(arguments: Mapping[str, Any]) -> dict[str, Any]:
    prompt = _nonempty_string(arguments, "prompt")
    wait = arguments.get("wait", False)
    if not isinstance(wait, bool):
        raise RpcError(-32602, '"wait" must be a boolean')
    timeout_sec = _timeout_value(arguments, "timeout_sec", DEFAULT_TOOL_WAIT_TIMEOUT_SEC)

    config = load_bridge_config()
    client = BridgeClient(config)
    try:
        session_id = _resolve_session_argument(arguments, client)
        if session_id is None:
            return _error_result("NO_BOUND_SESSION", NO_BOUND_SESSION_MESSAGE, config.token)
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
    timeout_sec = _timeout_value(arguments, "timeout_sec", DEFAULT_TOOL_WAIT_TIMEOUT_SEC)
    config = load_bridge_config()
    client = BridgeClient(config)
    try:
        session_id = _resolve_session_argument(arguments, client)
        if session_id is None:
            return _error_result("NO_BOUND_SESSION", NO_BOUND_SESSION_MESSAGE, config.token)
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


def _call_list_workspaces() -> dict[str, Any]:
    config = load_bridge_config()
    client = BridgeClient(config)
    try:
        return _success_result(client.list_workspaces(), config.token)
    except BridgeRequestError as error:
        return _error_result(error.code, error.message, config.token)


def _call_list_sessions(arguments: Mapping[str, Any]) -> dict[str, Any]:
    workspace = _optional_nonempty_string(arguments, "workspace")
    config = load_bridge_config()
    client = BridgeClient(config)
    try:
        return _success_result(client.list_sessions(workspace), config.token)
    except BridgeRequestError as error:
        return _error_result(error.code, error.message, config.token)


def _call_list_models() -> dict[str, Any]:
    config = load_bridge_config()
    client = BridgeClient(config)
    try:
        return _success_result(client.list_models(), config.token)
    except BridgeRequestError as error:
        return _error_result(error.code, error.message, config.token)


def _call_dsh_create_session(arguments: Mapping[str, Any]) -> dict[str, Any]:
    workspace = _nonempty_string(arguments, "workspace")
    title = _optional_nonempty_string(arguments, "title")
    model, provider, reasoning_effort = _model_selection_fields(arguments, required=False)
    bind = arguments.get("bind", True)
    if not isinstance(bind, bool):
        raise RpcError(-32602, '"bind" must be a boolean')
    config = load_bridge_config()
    client = BridgeClient(config)
    try:
        created = client.create_session(
            workspace,
            title,
            model=model,
            provider=provider,
            reasoning_effort=reasoning_effort,
        )
        if not bind:
            return _success_result({**created, "bound": False}, config.token)
        session_id = created.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return _error_result(
                "BRIDGE_PROTOCOL_ERROR",
                "The bridge reported a created session without a session_id.",
                config.token,
            )
        try:
            binding = client.bind_session(session_id)
        except BridgeRequestError as error:
            extra: dict[str, Any] = {"session_created": True, "session_id": session_id}
            if isinstance(created.get("workspace"), str):
                extra["workspace"] = created["workspace"]
            if isinstance(created.get("title"), str):
                extra["title"] = created["title"]
            return _error_result(
                error.code,
                f"The session was created (session_id: {session_id}) but binding it failed: {error.message} "
                "Do not create it again; call dsh_bind_session with this session_id to finish binding.",
                config.token,
                extra,
            )
        return _success_result(
            {
                **created,
                "bound": True,
                "default_workspace": binding.get("default_workspace"),
                "default_session_id": binding.get("default_session_id"),
            },
            config.token,
        )
    except BridgeRequestError as error:
        payload = error.payload
        created_session_id = payload.get("session_id")
        if (
            payload.get("session_created") is True
            and isinstance(created_session_id, str)
            and created_session_id
        ):
            extra: dict[str, Any] = {
                "session_created": True,
                "session_id": created_session_id,
            }
            for key in ("workspace", "title"):
                value = payload.get(key)
                if isinstance(value, str):
                    extra[key] = value
            return _error_result(
                error.code,
                f"The session was created (session_id: {created_session_id}) but finalizing it failed: "
                f"{error.message} Do not create it again; call dsh_bind_session with this session_id "
                "to finish binding or use the session id directly.",
                config.token,
                extra,
            )
        return _error_result(error.code, error.message, config.token)


def _call_dsh_get_binding() -> dict[str, Any]:
    config = load_bridge_config()
    client = BridgeClient(config)
    try:
        return _success_result(client.get_binding(), config.token)
    except BridgeRequestError as error:
        return _error_result(error.code, error.message, config.token)


def _call_dsh_bind_session(arguments: Mapping[str, Any]) -> dict[str, Any]:
    session_id = _nonempty_string(arguments, "session_id")
    workspace = _optional_nonempty_string(arguments, "workspace")
    config = load_bridge_config()
    client = BridgeClient(config)
    try:
        return _success_result(client.bind_session(session_id, workspace), config.token)
    except BridgeRequestError as error:
        return _error_result(error.code, error.message, config.token)


def _call_dsh_set_session_model(arguments: Mapping[str, Any]) -> dict[str, Any]:
    model, provider, reasoning_effort = _model_selection_fields(arguments, required=True)
    assert model is not None
    config = load_bridge_config()
    client = BridgeClient(config)
    try:
        session_id = _resolve_session_argument(arguments, client)
        if session_id is None:
            return _error_result("NO_BOUND_SESSION", NO_BOUND_SESSION_MESSAGE, config.token)
        return _success_result(
            client.set_session_model(session_id, model, provider, reasoning_effort),
            config.token,
        )
    except BridgeRequestError as error:
        return _error_result(error.code, error.message, config.token)


def _call_dsh_delete_session(arguments: Mapping[str, Any]) -> dict[str, Any]:
    session_id = _nonempty_string(arguments, "session_id")
    config = load_bridge_config()
    client = BridgeClient(config)
    try:
        return _success_result(client.delete_session(session_id), config.token)
    except BridgeRequestError as error:
        return _error_result(error.code, error.message, config.token)


def _call_dsh_cleanup_sessions(arguments: Mapping[str, Any]) -> dict[str, Any]:
    dry_run = arguments.get("dry_run", True)
    if not isinstance(dry_run, bool):
        raise RpcError(-32602, '"dry_run" must be a boolean')
    workspace = _optional_nonempty_string(arguments, "workspace")
    confirmed_ids: list[str] | None = None
    if "confirmed_session_ids" in arguments:
        raw_ids = arguments["confirmed_session_ids"]
        if not isinstance(raw_ids, list):
            raise RpcError(-32602, '"confirmed_session_ids" must be an array of session ids')
        confirmed_ids = []
        for item in raw_ids:
            if not isinstance(item, str) or not item.strip():
                raise RpcError(-32602, '"confirmed_session_ids" must contain only non-empty strings')
            if item not in confirmed_ids:
                confirmed_ids.append(item)
    config = load_bridge_config()
    if dry_run is False and confirmed_ids is None:
        return _error_result(
            "INVALID_REQUEST",
            '"confirmed_session_ids" is required when "dry_run" is false '
            "(use [] to confirm an empty cleanup)",
            config.token,
        )
    client = BridgeClient(config)
    try:
        return _success_result(
            client.cleanup_sessions(dry_run, workspace, confirmed_ids), config.token
        )
    except BridgeRequestError as error:
        return _error_result(error.code, error.message, config.token)


CODEX_NO_BOUND_SESSION_MESSAGE = (
    "No session_id was supplied and no default Codex session is bound. "
    "Call codex_list_workspaces then codex_list_sessions, create or bind a session, and retry."
)

CODEX_TOOL_ARGUMENTS: dict[str, frozenset[str]] = {
    "codex_health": frozenset(),
    "codex_list_models": frozenset(),
    "codex_list_sessions": frozenset({"workspace", "include_archived"}),
    "codex_list_workspaces": frozenset(),
    "codex_create_session": frozenset(
        {"workspace", "title", "model", "provider", "reasoning_effort", "sandbox_mode", "bind"}
    ),
    "codex_get_binding": frozenset(),
    "codex_bind_session": frozenset({"session_id", "workspace"}),
    "codex_set_session_model": frozenset({"session_id", "model", "provider", "reasoning_effort"}),
    "codex_delete_session": frozenset({"session_id"}),
    "codex_get_provider_policy": frozenset(),
    "codex_set_provider_policy": frozenset({"primary_provider", "fallback_provider"}),
    "codex_cleanup_sessions": frozenset({"workspace", "keep_per_workspace", "dry_run", "hard_delete", "min_age_sec"}),
    "codex_send_task": frozenset({"session_id", "prompt", "wait", "timeout_sec"}),
    "codex_wait_session": frozenset({"session_id", "timeout_sec"}),
}


def _default_codex_title(workspace: str) -> str:
    """CodexBridge requires a visible title; derive one when the caller omits it."""
    name = codex_bridge.workspace_name(codex_bridge.normalize_workspace_path(workspace))
    return f"Codex {name}" if name else "Codex session"


def _resolve_codex_session(arguments: Mapping[str, Any], bridge: codex_bridge.CodexBridge) -> str | None:
    raw = arguments.get("session_id")
    if raw is None:
        binding = bridge.get_binding()
        value = binding.get("default_session_id")
        return value if isinstance(value, str) and value.strip() else None
    if not isinstance(raw, str) or not raw.strip():
        raise RpcError(-32602, '"session_id" must be a non-empty string')
    return raw


def _call_codex_tool(name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Execute one codex_* tool. CodexBridgeError is mapped by call_tool."""
    bridge = codex_bridge.CodexBridge()
    token = _redaction_token()
    if name == "codex_health":
        return _success_result(bridge.health(), token)
    if name == "codex_list_models":
        return _success_result({"ok": True, "models": bridge.list_models()}, token)
    if name == "codex_list_workspaces":
        return _success_result({"ok": True, "workspaces": bridge.list_workspaces()}, token)
    if name == "codex_list_sessions":
        workspace = _optional_nonempty_string(arguments, "workspace")
        include_archived = arguments.get("include_archived", False)
        if not isinstance(include_archived, bool):
            raise RpcError(-32602, '"include_archived" must be a boolean')
        sessions = bridge.list_sessions(workspace, include_archived)
        return _success_result({"ok": True, "sessions": sessions}, token)
    if name == "codex_create_session":
        workspace = _nonempty_string(arguments, "workspace")
        title = _optional_nonempty_string(arguments, "title")
        if title is None:
            title = _default_codex_title(workspace)
        model, provider, reasoning_effort = _model_selection_fields(arguments, required=False)
        sandbox_mode = arguments.get("sandbox_mode", codex_bridge.DEFAULT_SANDBOX_MODE)
        if not isinstance(sandbox_mode, str) or sandbox_mode not in codex_bridge.SANDBOX_MODES:
            raise RpcError(
                -32602,
                '"sandbox_mode" must be one of: ' + ", ".join(codex_bridge.SANDBOX_MODES),
            )
        bind = arguments.get("bind", True)
        if not isinstance(bind, bool):
            raise RpcError(-32602, '"bind" must be a boolean')
        created = bridge.create_session(
            workspace,
            title,
            model=model,
            provider=provider,
            reasoning_effort=reasoning_effort,
            sandbox_mode=sandbox_mode,
            bind=bind,
        )
        return _success_result(created, token)
    if name == "codex_get_binding":
        return _success_result(bridge.get_binding(), token)
    if name == "codex_bind_session":
        session_id = _nonempty_string(arguments, "session_id")
        workspace = _optional_nonempty_string(arguments, "workspace")
        return _success_result(bridge.bind_session(session_id, workspace), token)
    if name == "codex_set_session_model":
        model, provider, reasoning_effort = _model_selection_fields(arguments, required=True)
        assert model is not None
        session_id = _resolve_codex_session(arguments, bridge)
        if session_id is None:
            return _error_result("NO_BOUND_SESSION", CODEX_NO_BOUND_SESSION_MESSAGE, token)
        return _success_result(
            bridge.set_session_model(session_id, model=model, provider=provider, reasoning_effort=reasoning_effort),
            token,
        )
    if name == "codex_delete_session":
        session_id = _nonempty_string(arguments, "session_id")
        return _success_result(bridge.delete_session(session_id), token)
    if name == "codex_get_provider_policy":
        return _success_result(bridge.get_provider_policy(), token)
    if name == "codex_set_provider_policy":
        primary_provider = arguments.get("primary_provider")
        if primary_provider is not None and not isinstance(primary_provider, str):
            raise RpcError(-32602, '"primary_provider" must be a string')
        fallback_provider = arguments.get("fallback_provider", codex_bridge._UNSET)
        if fallback_provider is not codex_bridge._UNSET and fallback_provider is not None and not isinstance(fallback_provider, str):
            raise RpcError(-32602, '"fallback_provider" must be a string or null')
        return _success_result(bridge.set_provider_policy(primary_provider, fallback_provider), token)
    if name == "codex_cleanup_sessions":
        workspace = _optional_nonempty_string(arguments, "workspace")
        keep_per_workspace = arguments.get("keep_per_workspace", 3)
        dry_run = arguments.get("dry_run", True)
        hard_delete = arguments.get("hard_delete", False)
        min_age_sec = _non_negative_number(arguments, "min_age_sec", 60.0)
        return _success_result(
            bridge.cleanup_sessions(
                workspace=workspace,
                keep_per_workspace=keep_per_workspace,
                dry_run=dry_run,
                hard_delete=hard_delete,
                min_age_sec=min_age_sec,
            ),
            token,
        )
    if name == "codex_send_task":
        prompt = _nonempty_string(arguments, "prompt")
        wait = arguments.get("wait", False)
        if not isinstance(wait, bool):
            raise RpcError(-32602, '"wait" must be a boolean')
        timeout_sec = _timeout_value(arguments, "timeout_sec", DEFAULT_TOOL_WAIT_TIMEOUT_SEC)
        session_id = _resolve_codex_session(arguments, bridge)
        if session_id is None:
            return _error_result("NO_BOUND_SESSION", CODEX_NO_BOUND_SESSION_MESSAGE, token)
        sent = bridge.send_task(prompt, session_id, wait=False)
        if not wait:
            return _success_result(sent, token)
        accepted_id = sent.get("session_id")
        wait_id = accepted_id if isinstance(accepted_id, str) and accepted_id else session_id
        accepted_turn = sent.get("turn_id")
        try:
            waited = bridge.wait_session(wait_id, timeout_sec)
        except codex_bridge.CodexBridgeError as error:
            extra: dict[str, Any] = {"send_accepted": True, "session_id": wait_id}
            if isinstance(accepted_turn, str):
                extra["turn_id"] = accepted_turn
            return _error_result(
                error.code,
                f"The task was already accepted by session '{wait_id}' "
                f"(turn_id: {accepted_turn if isinstance(accepted_turn, str) else 'unknown'}), "
                f"but waiting for completion failed: {error.message} "
                "Do not send the task again; call codex_wait_session with the same session_id "
                "to continue waiting.",
                token,
                extra,
            )
        if isinstance(accepted_turn, str):
            waited = {**waited, "turn_id": accepted_turn}
        return _success_result(waited, token)
    if name == "codex_wait_session":
        timeout_sec = _timeout_value(arguments, "timeout_sec", DEFAULT_TOOL_WAIT_TIMEOUT_SEC)
        session_id = _resolve_codex_session(arguments, bridge)
        if session_id is None:
            return _error_result("NO_BOUND_SESSION", CODEX_NO_BOUND_SESSION_MESSAGE, token)
        return _success_result(bridge.wait_session(session_id, timeout_sec), token)
    raise RpcError(-32602, f"Unknown tool: {name}")


def call_tool(name: str, arguments: Any) -> dict[str, Any]:
    """Validate and execute one tool. Protocol errors raise RpcError."""
    if name not in TOOL_NAMES:
        raise RpcError(-32602, f"Unknown tool: {name}")

    if name in CODEX_TOOL_ARGUMENTS:
        try:
            validated = _arguments_object(arguments, CODEX_TOOL_ARGUMENTS[name])
            return _call_codex_tool(name, validated)
        except RpcError:
            raise
        except codex_bridge.CodexBridgeError as error:
            return _error_result(error.code, error.message, _redaction_token(), error.payload)
        except Exception as error:  # noqa: BLE001 - do not leak internals or a token
            _log(f"unexpected codex tool error type={type(error).__name__}")
            return _error_result(
                "CODEX_CLIENT_ERROR",
                "The Codex bridge client hit an unexpected local error; no task state was changed by this failure decision.",
                _redaction_token(),
            )

    try:
        if name == "dsh_health":
            _arguments_object(arguments, frozenset())
            return _call_health()
        if name == "dsh_list_models":
            _arguments_object(arguments, frozenset())
            return _call_list_models()
        if name == "dsh_list_workspaces":
            _arguments_object(arguments, frozenset())
            return _call_list_workspaces()
        if name == "dsh_list_sessions":
            validated = _arguments_object(arguments, frozenset({"workspace"}))
            return _call_list_sessions(validated)
        if name == "dsh_create_session":
            validated = _arguments_object(
                arguments,
                frozenset({"workspace", "title", "model", "provider", "reasoning_effort", "bind"}),
            )
            return _call_dsh_create_session(validated)
        if name == "dsh_get_binding":
            _arguments_object(arguments, frozenset())
            return _call_dsh_get_binding()
        if name == "dsh_bind_session":
            validated = _arguments_object(arguments, frozenset({"session_id", "workspace"}))
            return _call_dsh_bind_session(validated)
        if name == "dsh_set_session_model":
            validated = _arguments_object(
                arguments,
                frozenset({"session_id", "model", "provider", "reasoning_effort"}),
            )
            return _call_dsh_set_session_model(validated)
        if name == "dsh_delete_session":
            validated = _arguments_object(arguments, frozenset({"session_id"}))
            return _call_dsh_delete_session(validated)
        if name == "dsh_cleanup_sessions":
            validated = _arguments_object(
                arguments, frozenset({"dry_run", "workspace", "confirmed_session_ids"})
            )
            return _call_dsh_cleanup_sessions(validated)
        if name == "dsh_send_task":
            validated = _arguments_object(arguments, frozenset({"session_id", "prompt", "wait", "timeout_sec"}))
            return _call_dsh_send_task(validated)
        if name == "dsh_wait_session":
            validated = _arguments_object(arguments, frozenset({"session_id", "timeout_sec"}))
            return _call_dsh_wait_session(validated)
    except BridgeConfigError as error:
        return _error_result("BRIDGE_CONFIG_ERROR", str(error), _redaction_token())
    except RpcError:
        raise
    except Exception as error:  # noqa: BLE001 - do not leak internals or a token
        _log(f"unexpected tool error type={type(error).__name__}")
        return _error_result(
            "BRIDGE_CLIENT_ERROR",
            "The DSH bridge client hit an unexpected local error; no task state was changed by this failure decision.",
            _redaction_token(),
        )


def invoke_tool(name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Execute one registered tool for non-MCP callers such as bridge_cli.py.

    Reuses call_tool's TOOLS whitelist, argument validation, dispatch, and
    redaction. Unknown tools and malformed arguments become a redacted JSON
    error result tagged INVALID_TOOL_CALL_CODE instead of raising RpcError, so
    a CLI can map them to its parameter-error exit code.
    """
    try:
        return call_tool(name, arguments)
    except RpcError as error:
        result = _error_result(INVALID_TOOL_CALL_CODE, error.message, _redaction_token())
        result[LOCAL_TOOL_CALL_ERROR_FLAG] = True
        return result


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
            "Choose a project with dsh_list_workspaces, then its sessions with "
            "dsh_list_sessions. Bind explicitly with dsh_bind_session or create one with "
            "dsh_create_session(bind=true). Never ask for or print the bridge token. "
            "Use dsh_list_models for the models currently available in DeepSeek Harness and pass only a "
            "returned model/reasoning id to dsh_create_session or dsh_set_session_model; never invent "
            "model ids. Use dsh_set_session_model only for an idle session and never to send a task. "
            "When a model id exists under several providers, pass the provider returned by "
            "dsh_list_models. Delete sessions only after confirming they are no longer needed: "
            "dsh_delete_session requires an explicit session_id and refuses running or bound sessions. "
            "For batch stale-session cleanup use dsh_cleanup_sessions: dry_run defaults to true and "
            "only previews candidates; pass dry_run=false after confirming they are no longer needed. "
            "confirmed_session_ids is required when dry_run=false: pass the confirmed ids from that "
            "preview to limit deletion to those candidates, or [] to confirm an empty cleanup. "
            "It only touches bridge-managed sessions that are idle, unbound and both beyond "
            "keep_per_workspace and older than max_age_days. "
            "Codex CLI sessions use the symmetric codex_* tools (codex_health, codex_list_workspaces, "
            "codex_list_sessions, codex_list_models, codex_create_session, codex_get_binding, "
            "codex_bind_session, codex_set_session_model, codex_delete_session, codex_send_task, "
            "codex_wait_session) with the same project-to-session workflow and model catalog discipline; "
            "codex_create_session defaults to sandbox_mode=read-only, so use that for independent review "
            "sessions. Codex errors such as CODEX_NOT_FOUND mean the Codex backend is offline: fall back "
            "gracefully to reviewing personally instead of retrying. "
            "A single dsh_wait_session call is capped at 120 seconds; use wait_cli.py "
            "as a background task for longer work (--backend codex for Codex sessions). "
            "A single codex_wait_session call is likewise capped at 120 seconds. Check completed/timed_out/input_required "
            "before treating a task as finished, never resend after a timeout, and stop "
            "after at most two automatic repair rounds."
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
    payload = line.encode("utf-8") + b"\n"
    with _STDOUT_LOCK:
        sys.stdout.buffer.write(payload)
        sys.stdout.buffer.flush()


def _is_async_message(message: Any) -> bool:
    """Only tools/call requests need a worker; control requests stay ordered."""
    if isinstance(message, list):
        return any(_is_async_message(item) for item in message)
    if not isinstance(message, dict):
        return False
    return (
        message.get("jsonrpc") == "2.0"
        and message.get("method") == "tools/call"
        and "id" in message
    )


def _handle_and_write(message: Any) -> None:
    try:
        responses = _handle_message(message)
        if responses is not None:
            _write_message(responses)
    except (BrokenPipeError, OSError):
        return


def main() -> int:
    """Serve JSON-RPC messages until stdin closes. Only JSON-RPC goes to stdout."""
    try:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="dsh-mcp") as executor:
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

                if _is_async_message(message):
                    executor.submit(_handle_and_write, message)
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
