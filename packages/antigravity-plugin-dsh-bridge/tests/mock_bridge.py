"""Loopback mock of the DSH bridge REST API used by Python tests.

This file is intentionally not named test_*.py so unittest discovery ignores it.
It validates the Authorization header and exposes the v0.4.1 bridge routes:
health, models, workspaces, sessions (list/filter/create/set model/delete),
sessions/cleanup, send, wait, and binding.
"""

from __future__ import annotations

import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit


def _workspace_key(value: str) -> str:
    return value.replace("\\", "/").rstrip("/").lower()


MODEL_CATALOG: list[dict[str, Any]] = [
    {
        "id": "model-a",
        "name": "Alpha",
        "provider": "main",
        "provider_name": "Main Provider",
        "reasoning_efforts": [
            {"id": "low", "name": "Low"},
            {"id": "high", "name": "High"},
        ],
        "default_reasoning_effort": "high",
        "is_default": True,
    },
    {
        "id": "model-b",
        "name": "Beta",
        "provider": "main",
        "provider_name": "Main Provider",
        "reasoning_efforts": [],
        "default_reasoning_effort": None,
        "is_default": False,
    },
]


class _MockHandler(BaseHTTPRequestHandler):
    bridge: "MockBridge"
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        if self.headers.get("Authorization") != f"Bearer {self.bridge.token}":
            self._send(401, {"ok": False, "error": "UNAUTHORIZED"})
            return False
        return True

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            parsed: Any = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("invalid JSON body") from error
        if not isinstance(parsed, dict):
            raise ValueError("body must be a JSON object")
        return parsed

    def do_GET(self) -> None:
        if not self._authorized():
            return
        parsed = urlsplit(self.path)
        query = {key: values[0] for key, values in parse_qs(parsed.query, keep_blank_values=True).items()}
        self.bridge._record("GET", parsed.path, query, None)
        try:
            self._handle_get(parsed.path, query)
        except Exception as error:  # pragma: no cover - defensive mock path
            self._send(500, {"ok": False, "error": "MOCK_ERROR", "message": str(error)})

    def do_POST(self) -> None:
        if not self._authorized():
            return
        parsed = urlsplit(self.path)
        try:
            body = self._read_json()
        except ValueError as error:
            self._send(400, {"ok": False, "error": "INVALID_JSON", "message": str(error)})
            return
        self.bridge._record("POST", parsed.path, {}, body)
        try:
            self._handle_post(parsed.path, body)
        except Exception as error:  # pragma: no cover - defensive mock path
            self._send(500, {"ok": False, "error": "MOCK_ERROR", "message": str(error)})

    def do_PUT(self) -> None:
        if not self._authorized():
            return
        parsed = urlsplit(self.path)
        try:
            body = self._read_json()
        except ValueError as error:
            self._send(400, {"ok": False, "error": "INVALID_JSON", "message": str(error)})
            return
        self.bridge._record("PUT", parsed.path, {}, body)
        try:
            self._handle_put(parsed.path, body)
        except Exception as error:  # pragma: no cover - defensive mock path
            self._send(500, {"ok": False, "error": "MOCK_ERROR", "message": str(error)})

    def do_DELETE(self) -> None:
        if not self._authorized():
            return
        parsed = urlsplit(self.path)
        self.bridge._record("DELETE", parsed.path, {}, None)
        try:
            self._handle_delete(parsed.path)
        except Exception as error:  # pragma: no cover - defensive mock path
            self._send(500, {"ok": False, "error": "MOCK_ERROR", "message": str(error)})

    def _list_sessions(self, query: dict[str, str]) -> list[dict[str, Any]]:
        workspace_filter = query.get("workspace")
        filter_key = None if workspace_filter is None else _workspace_key(workspace_filter)
        rows: list[dict[str, Any]] = []
        for session_id, session in self.bridge.sessions.items():
            if filter_key is not None and _workspace_key(session["workspace"]) != filter_key:
                continue
            rows.append(
                {
                    "id": session_id,
                    "title": session["title"],
                    "workspace": session["workspace"],
                    "status": "running" if session["running"] else "idle",
                    "updated_at": session["updated_at"],
                    "model": session.get("model", "model-a"),
                    "model_provider": session.get("model_provider", "main"),
                    "reasoning_effort": session.get("reasoning_effort"),
                    "current_task_preview": self.bridge._preview(session.get("prompt")),
                }
            )
        return rows

    def _workspaces(self) -> list[dict[str, Any]]:
        groups: dict[str, dict[str, Any]] = {}
        for session in self.bridge.sessions.values():
            workspace = session["workspace"]
            key = _workspace_key(workspace)
            item = groups.get(key)
            if item is None:
                item = {
                    "path": workspace,
                    "name": workspace.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1],
                    "session_count": 0,
                    "running_count": 0,
                    "last_updated_at": session["updated_at"],
                }
                groups[key] = item
            item["session_count"] += 1
            if session["running"]:
                item["running_count"] += 1
            item["last_updated_at"] = max(item["last_updated_at"], session["updated_at"])
        return sorted(groups.values(), key=lambda item: (-item["last_updated_at"], item["path"]))

    def _binding_payload(self) -> dict[str, Any]:
        with self.bridge._lock:
            return {"ok": True, **self.bridge._binding}

    def _handle_get(self, path: str, query: dict[str, str]) -> None:
        if path == "/health":
            self._send(
                200,
                {
                    "ok": True,
                    "version": "0.4.1",
                    "pid": 1234,
                    "port": self.bridge.port,
                    "uptime_sec": 42,
                },
            )
            return
        if path == "/models":
            self._send(200, {"ok": True, "models": self.bridge.model_catalog})
            return
        if path == "/workspaces":
            self._send(200, {"ok": True, "workspaces": self._workspaces()})
            return
        if path == "/sessions":
            self._send(200, {"ok": True, "sessions": self._list_sessions(query)})
            return
        if path == "/binding":
            self._send(200, self._binding_payload())
            return
        session_id = self.bridge._session_from_wait_path(path)
        if session_id is None:
            self._send(404, {"ok": False, "error": "NOT_FOUND"})
            return
        try:
            timeout_sec = float(query.get("timeout_sec", "120"))
        except ValueError:
            self._send(400, {"ok": False, "error": "INVALID_TIMEOUT"})
            return
        self._send(200, self.bridge._wait_response(session_id, timeout_sec))

    def _handle_post(self, path: str, body: dict[str, Any]) -> None:
        if path == "/sessions/cleanup":
            allowed_fields = {"dry_run", "workspace", "confirmed_session_ids"}
            if any(key not in allowed_fields for key in body):
                self._send(400, {"ok": False, "error": "INVALID_REQUEST"})
                return
            dry_run = body.get("dry_run", True)
            workspace = body.get("workspace")
            if "dry_run" in body and not isinstance(dry_run, bool):
                self._send(400, {"ok": False, "error": "INVALID_REQUEST"})
                return
            if workspace is not None and (not isinstance(workspace, str) or not workspace.strip()):
                self._send(400, {"ok": False, "error": "INVALID_REQUEST"})
                return
            confirmed_ids: list[str] | None = None
            if "confirmed_session_ids" in body:
                raw_ids = body.get("confirmed_session_ids")
                if not isinstance(raw_ids, list):
                    self._send(400, {"ok": False, "error": "INVALID_REQUEST"})
                    return
                confirmed_ids = []
                for item in raw_ids:
                    if not isinstance(item, str) or not item.strip():
                        self._send(400, {"ok": False, "error": "INVALID_REQUEST"})
                        return
                    if item not in confirmed_ids:
                        confirmed_ids.append(item)
            if dry_run is False and confirmed_ids is None:
                self._send(400, {"ok": False, "error": "INVALID_REQUEST"})
                return
            # The real server always runs manual cleanups with ignoreEnabled=true,
            # even when the automatic-cleanup policy is disabled.
            result = self.bridge.run_cleanup(
                dry_run=dry_run,
                workspace=workspace,
                ignore_enabled=True,
                confirmed_session_ids=confirmed_ids,
            )
            with self.bridge._lock:
                self.bridge.cleanup_calls.append(
                    {
                        "dry_run": dry_run,
                        "workspace": workspace,
                        "confirmed_session_ids": confirmed_ids,
                        "result": copy.deepcopy(result),
                    }
                )
            self._send(200, result)
            return
        if path == "/sessions":
            workspace = body.get("workspace")
            title = body.get("title")
            if not isinstance(workspace, str) or not workspace.strip():
                self._send(400, {"ok": False, "error": "INVALID_REQUEST"})
                return
            if title is not None and (not isinstance(title, str) or not title.strip()):
                self._send(400, {"ok": False, "error": "INVALID_REQUEST"})
                return
            model = body.get("model")
            provider = body.get("provider")
            reasoning_effort = body.get("reasoning_effort")
            if provider is not None and (not isinstance(provider, str) or not provider.strip()):
                self._send(400, {"ok": False, "error": "INVALID_REQUEST"})
                return
            if model is None and provider is not None:
                self._send(400, {"ok": False, "error": "INVALID_REQUEST"})
                return
            model_info: dict[str, Any] | None = None
            if model is not None:
                resolved, resolve_error = self.bridge._resolve_model(model, provider)
                if resolve_error is not None:
                    self._send(
                        404 if resolve_error == "MODEL_NOT_FOUND" else 400,
                        {"ok": False, "error": resolve_error},
                    )
                    return
                assert resolved is not None
                model_info = resolved
                effort_ids = {item["id"] for item in model_info["reasoning_efforts"]}
                if reasoning_effort is not None and reasoning_effort not in effort_ids:
                    self._send(400, {"ok": False, "error": "REASONING_EFFORT_NOT_SUPPORTED"})
                    return
            elif reasoning_effort is not None:
                self._send(400, {"ok": False, "error": "INVALID_REQUEST"})
                return
            with self.bridge._lock:
                self.bridge._created_counter += 1
                session_id = f"created-{self.bridge._created_counter}"
                self.bridge.sessions[session_id] = {
                    "title": "" if title is None else title.strip(),
                    "workspace": workspace,
                    "updated_at": 1_700_000_100_000 + self.bridge._created_counter,
                    "prompt": None,
                    "running": False,
                    "model": "model-a" if model is None else model,
                    "model_provider": "main" if model_info is None else model_info["provider"],
                    "reasoning_effort": reasoning_effort,
                }
                if session_id not in self.bridge.managed_session_ids:
                    self.bridge.managed_session_ids.append(session_id)
                created = {
                    "ok": True,
                    "session_id": session_id,
                    "title": "" if title is None else title.strip(),
                    "workspace": workspace,
                    "status": "idle",
                    "model": "model-a" if model is None else model,
                    "model_provider": "main" if model_info is None else model_info["provider"],
                    "reasoning_effort": reasoning_effort,
                }
            if self.bridge.fail_create_title and title is not None:
                self._send(
                    400,
                    {
                        "ok": False,
                        "error": "INVALID_TITLE",
                        "session_created": True,
                        "session_id": session_id,
                        "workspace": workspace,
                        "title": "",
                    },
                )
                return
            self._send(200, created)
            return
        session_id = self.bridge._session_from_send_path(path)
        if session_id is None:
            self._send(404, {"ok": False, "error": "NOT_FOUND"})
            return
        session = self.bridge.sessions.get(session_id)
        if session is None:
            self._send(404, {"ok": False, "error": "SESSION_NOT_FOUND"})
            return
        if session["running"] or session_id == "busy":
            self._send(409, {"ok": False, "error": "SESSION_BUSY"})
            return
        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            self._send(400, {"ok": False, "error": "INVALID_REQUEST"})
            return
        with self.bridge._lock:
            session["prompt"] = prompt
            session["running"] = True
            self.bridge._turn_counter += 1
            turn_id = f"turn-{session_id}-{self.bridge._turn_counter}"
        self._send(200, {"ok": True, "session_id": session_id, "turn_id": turn_id, "status": "running"})

    def _handle_put(self, path: str, body: dict[str, Any]) -> None:
        if path.startswith("/sessions/") and path.endswith("/model"):
            encoded = path[len("/sessions/") : -len("/model")]
            session_id = unquote(encoded)
            session = self.bridge.sessions.get(session_id)
            if session is None:
                self._send(404, {"ok": False, "error": "SESSION_NOT_FOUND"})
                return
            if session["running"]:
                self._send(409, {"ok": False, "error": "SESSION_BUSY"})
                return
            model = body.get("model")
            provider = body.get("provider")
            reasoning_effort = body.get("reasoning_effort")
            if not isinstance(model, str) or not model:
                self._send(400, {"ok": False, "error": "INVALID_REQUEST"})
                return
            if provider is not None and (not isinstance(provider, str) or not provider.strip()):
                self._send(400, {"ok": False, "error": "INVALID_REQUEST"})
                return
            resolved, resolve_error = self.bridge._resolve_model(model, provider)
            if resolve_error is not None:
                self._send(
                    404 if resolve_error == "MODEL_NOT_FOUND" else 400,
                    {"ok": False, "error": resolve_error},
                )
                return
            assert resolved is not None
            model_info = resolved
            effort_ids = {item["id"] for item in model_info["reasoning_efforts"]}
            if reasoning_effort is not None and reasoning_effort not in effort_ids:
                self._send(400, {"ok": False, "error": "REASONING_EFFORT_NOT_SUPPORTED"})
                return
            with self.bridge._lock:
                session["model"] = model
                session["model_provider"] = model_info["provider"]
                session["reasoning_effort"] = reasoning_effort
                session["updated_at"] += 1
            self._send(
                200,
                {
                    "ok": True,
                    "session_id": session_id,
                    "model": model,
                    "model_provider": model_info["provider"],
                    "reasoning_effort": reasoning_effort,
                },
            )
            return
        if path != "/binding":
            self._send(404, {"ok": False, "error": "NOT_FOUND"})
            return
        if self.bridge.fail_bind:
            self._send(500, {"ok": False, "error": "BINDING_FAILURE"})
            return
        session_id = body.get("session_id")
        if session_id is None:
            with self.bridge._lock:
                self.bridge._binding = {"default_workspace": None, "default_session_id": None}
                payload = dict(self.bridge._binding)
            self._send(200, {"ok": True, **payload})
            return
        if not isinstance(session_id, str) or not session_id.strip():
            self._send(400, {"ok": False, "error": "INVALID_REQUEST"})
            return
        session = self.bridge.sessions.get(session_id)
        if session is None:
            self._send(404, {"ok": False, "error": "SESSION_NOT_FOUND"})
            return
        workspace = body.get("workspace")
        if workspace is None:
            workspace = session["workspace"]
        elif not isinstance(workspace, str) or not workspace.strip():
            self._send(400, {"ok": False, "error": "INVALID_REQUEST"})
            return
        if _workspace_key(workspace) != _workspace_key(session["workspace"]):
            self._send(400, {"ok": False, "error": "WORKSPACE_MISMATCH"})
            return
        with self.bridge._lock:
            self.bridge._binding = {
                "default_workspace": workspace,
                "default_session_id": session_id,
            }
            if session_id not in self.bridge.managed_session_ids:
                self.bridge.managed_session_ids.append(session_id)
            payload = dict(self.bridge._binding)
        self._send(200, {"ok": True, **payload})

    def _handle_delete(self, path: str) -> None:
        prefix = "/sessions/"
        if not path.startswith(prefix):
            self._send(404, {"ok": False, "error": "NOT_FOUND"})
            return
        encoded = path[len(prefix) :]
        if not encoded or "/" in encoded:
            self._send(404, {"ok": False, "error": "NOT_FOUND"})
            return
        session_id = unquote(encoded)
        with self.bridge._lock:
            if self.bridge._binding.get("default_session_id") == session_id:
                status, payload = 409, {"ok": False, "error": "SESSION_BOUND"}
            else:
                session = self.bridge.sessions.get(session_id)
                if session is None:
                    status, payload = 404, {"ok": False, "error": "SESSION_NOT_FOUND"}
                elif session.get("running", False):
                    status, payload = 409, {"ok": False, "error": "SESSION_BUSY"}
                elif self.bridge.delete_unsupported:
                    status, payload = 501, {"ok": False, "error": "SESSION_DELETE_UNSUPPORTED"}
                else:
                    del self.bridge.sessions[session_id]
                    if session_id in self.bridge.managed_session_ids:
                        self.bridge.managed_session_ids.remove(session_id)
                    status = 200
                    payload = {
                        "ok": True,
                        "session_id": session_id,
                        "deleted_session_ids": [session_id],
                    }
        self._send(status, payload)


class MockBridge:
    def __init__(self, token: str) -> None:
        self.token = token
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._turn_counter = 0
        self._created_counter = 0
        self.fail_bind = False
        self.fail_create_title = False
        self.delete_unsupported = False
        self.cleanup_calls: list[dict[str, Any]] = []
        self.cleanup_now: int | None = None
        self.cleanup_delete_failures: dict[str, str] = {}
        self.last_cleanup_result: dict[str, Any] | None = None
        self.policy: dict[str, Any] = {
            "enabled": True,
            "keep_per_workspace": 3,
            "max_age_days": 7,
            "interval_minutes": 60,
        }
        self.managed_session_ids: list[str] = []
        self._binding = {"default_workspace": None, "default_session_id": None}
        self.model_catalog = copy.deepcopy(MODEL_CATALOG)
        self.port = 0
        self.sessions: dict[str, dict[str, Any]] = {
            "s1": {
                "title": "Feature session",
                "workspace": "C:/workspace/sample",
                "updated_at": 1_700_000_000_000,
                "prompt": None,
                "running": False,
            },
            "quick": {
                "title": "Quick fire session",
                "workspace": "C:/workspace/quick",
                "updated_at": 1_700_000_000_001,
                "prompt": None,
                "running": False,
            },
            "slow": {
                "title": "Long running session",
                "workspace": "C:/workspace/slow",
                "updated_at": 1_700_000_000_002,
                "prompt": None,
                "running": False,
            },
            "ask": {
                "title": "Needs approval session",
                "workspace": "C:/workspace/ask",
                "updated_at": 1_700_000_000_003,
                "prompt": None,
                "running": False,
            },
            "leak": {
                "title": "Leaky output session",
                "workspace": "C:/workspace/leak",
                "updated_at": 1_700_000_000_004,
                "prompt": None,
                "running": False,
            },
            "flaky": {
                "title": "Flaky wait session",
                "workspace": "C:/workspace/flaky",
                "updated_at": 1_700_000_000_006,
                "prompt": None,
                "running": False,
                "wait_failures": 1,
            },
            "busy": {
                "title": "Busy session",
                "workspace": "C:/workspace/busy",
                "updated_at": 1_700_000_000_005,
                "prompt": None,
                "running": True,
            },
            "hold": {
                "title": "Blocking wait session",
                "workspace": "C:/workspace/hold",
                "updated_at": 1_700_000_000_007,
                "prompt": None,
                "running": False,
                "wait_sleep": 0.8,
                "never_complete": True,
            },
            "segment": {
                "title": "Segmented wait session",
                "workspace": "C:/workspace/slow",
                "updated_at": 1_700_000_000_008,
                "prompt": "segmented task",
                "running": False,
                "timeouts_before_completion": 1,
            },
        }

    def _resolve_model(
        self, model_id: str, provider: str | None
    ) -> tuple[dict[str, Any] | None, str | None]:
        matches = [
            model
            for model in self.model_catalog
            if model["id"] == model_id and (provider is None or model["provider"] == provider)
        ]
        if not matches:
            return None, "MODEL_NOT_FOUND"
        if len(matches) > 1:
            return None, "MODEL_AMBIGUOUS"
        return matches[0], None

    @staticmethod
    def _preview(prompt: Any) -> str:
        if not isinstance(prompt, str):
            return ""
        for line in prompt.splitlines():
            collapsed = " ".join(line.split())
            if collapsed:
                return collapsed[:120] + ("…" if len(collapsed) > 120 else "")
        return ""

    def _record(self, method: str, path: str, query: dict[str, str], body: dict[str, Any] | None) -> None:
        with self._lock:
            self.calls.append({"method": method, "path": path, "query": query, "body": body})

    def _now_ms(self) -> int:
        return int(time.time() * 1000) if self.cleanup_now is None else int(self.cleanup_now)

    def run_cleanup(
        self,
        *,
        dry_run: bool = False,
        workspace: str | None = None,
        ignore_enabled: bool = False,
        confirmed_session_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Mirror BridgeSessionCleanupService.executeCleanup for the mock state."""
        with self._lock:
            ran_at = self._now_ms()
            policy = copy.deepcopy(self.policy)
            if not dry_run and not ignore_enabled and not policy["enabled"]:
                result: dict[str, Any] = {
                    "ok": True,
                    "dry_run": False,
                    "skipped_disabled": True,
                    "policy": policy,
                    "candidates": [],
                    "deleted_session_ids": [],
                    "skipped": [],
                    "errors": [],
                    "unsupported": False,
                    "ran_at": ran_at,
                }
                self.last_cleanup_result = result
                return result

            bound_id = self._binding.get("default_session_id")
            managed_ids = list(self.managed_session_ids)
            managed_set = set(managed_ids)
            if workspace is None and not dry_run and managed_ids:
                missing_ids = [sid for sid in managed_ids if sid not in self.sessions]
                if missing_ids:
                    self.managed_session_ids = [
                        sid for sid in self.managed_session_ids if sid not in missing_ids
                    ]

            workspace_key = None if workspace is None else _workspace_key(workspace)
            groups: dict[str, list[tuple[str, dict[str, Any]]]] = {}
            for session_id, session in self.sessions.items():
                if session_id not in managed_set:
                    continue
                if workspace_key is not None and _workspace_key(session["workspace"]) != workspace_key:
                    continue
                groups.setdefault(_workspace_key(session["workspace"]), []).append((session_id, session))

            max_age_ms = policy["max_age_days"] * 86_400_000
            candidates: list[dict[str, Any]] = []
            skipped: list[dict[str, str]] = []
            for bucket in groups.values():
                bucket.sort(key=lambda item: (-item[1]["updated_at"], item[0]))
                for index in range(policy["keep_per_workspace"], len(bucket)):
                    session_id, session = bucket[index]
                    if bound_id is not None and session_id == bound_id:
                        skipped.append({"session_id": session_id, "reason": "bound"})
                        continue
                    if session.get("running", False):
                        skipped.append({"session_id": session_id, "reason": "busy"})
                        continue
                    if ran_at - session["updated_at"] < max_age_ms:
                        continue
                    candidates.append(
                        {
                            "session_id": session_id,
                            "title": session.get("title", ""),
                            "workspace": session["workspace"],
                            "updated_at": session["updated_at"],
                        }
                    )

            deleted_ids: list[str] = []
            errors: list[dict[str, str]] = []
            untracked_ids: list[str] = []
            unsupported = False
            confirmed_set = (
                None if confirmed_session_ids is None else set(confirmed_session_ids)
            )
            if not dry_run:
                for candidate in candidates:
                    session_id = candidate["session_id"]
                    if confirmed_set is not None and session_id not in confirmed_set:
                        continue
                    session = self.sessions.get(session_id)
                    if session is None:
                        skipped.append({"session_id": session_id, "reason": "not_found"})
                        untracked_ids.append(session_id)
                        continue
                    if bound_id is not None and session_id == bound_id:
                        skipped.append({"session_id": session_id, "reason": "bound"})
                        continue
                    if session.get("running", False):
                        skipped.append({"session_id": session_id, "reason": "busy"})
                        continue
                    if self.delete_unsupported:
                        unsupported = True
                        break
                    failure = self.cleanup_delete_failures.get(session_id)
                    if failure is not None:
                        errors.append({"session_id": session_id, "error": failure})
                        continue
                    del self.sessions[session_id]
                    deleted_ids.append(session_id)
                    untracked_ids.append(session_id)
                if untracked_ids:
                    self.managed_session_ids = [
                        sid for sid in self.managed_session_ids if sid not in untracked_ids
                    ]

            result = {
                "ok": True,
                "dry_run": dry_run,
                "skipped_disabled": False,
                "policy": policy,
                "candidates": candidates,
                "deleted_session_ids": deleted_ids,
                "skipped": skipped,
                "errors": errors,
                "unsupported": unsupported,
                "ran_at": ran_at,
            }
            self.last_cleanup_result = result
            return result

    @staticmethod
    def _session_from_wait_path(path: str) -> str | None:
        prefix = "/sessions/"
        suffix = "/wait"
        if not path.startswith(prefix) or not path.endswith(suffix):
            return None
        encoded = path[len(prefix) : -len(suffix)]
        if not encoded or "/" in encoded:
            return None
        return unquote(encoded)

    @staticmethod
    def _session_from_send_path(path: str) -> str | None:
        prefix = "/sessions/"
        suffix = "/send"
        if not path.startswith(prefix) or not path.endswith(suffix):
            return None
        encoded = path[len(prefix) : -len(suffix)]
        if not encoded or "/" in encoded:
            return None
        return unquote(encoded)

    def _wait_response(self, session_id: str, timeout_sec: float) -> dict[str, Any]:
        session = self.sessions.get(session_id)
        if session is None:
            return {"ok": False, "error": "SESSION_NOT_FOUND"}
        wait_sleep = session.get("wait_sleep")
        if wait_sleep:
            time.sleep(float(wait_sleep))
        if session.get("never_complete"):
            return {
                "ok": True,
                "session_id": session_id,
                "status": "running",
                "completed": False,
                "timed_out": True,
                "elapsed_sec": timeout_sec,
            }
        if session.get("wait_failures", 0) > 0:
            session["wait_failures"] -= 1
            return {"ok": False, "error": "TEMPORARY_FAILURE"}
        timeouts = session.get("timeouts_before_completion", 0)
        if timeouts > 0:
            session["timeouts_before_completion"] = timeouts - 1
            session["running"] = True
            return {
                "ok": True,
                "session_id": session_id,
                "status": "running",
                "completed": False,
                "timed_out": True,
                "elapsed_sec": timeout_sec,
            }
        if session_id == "ask":
            return {
                "ok": True,
                "session_id": session_id,
                "status": "running",
                "completed": False,
                "timed_out": False,
                "input_required": True,
                "pending_input": ["approval"],
                "elapsed_sec": 0.01,
            }
        if session_id == "leak":
            session["running"] = False
            return {
                "ok": True,
                "session_id": session_id,
                "status": "idle",
                "completed": True,
                "elapsed_sec": 0.01,
                "last_assistant_message": f"FINAL: token={self.token}",
            }
        if session_id in {"busy", "slow"}:
            return {
                "ok": True,
                "session_id": session_id,
                "status": "running",
                "completed": False,
                "timed_out": True,
                "elapsed_sec": timeout_sec,
            }
        if not session["running"]:
            # Untracked wait on an idle session behaves like DSH: immediate idle.
            return {
                "ok": True,
                "session_id": session_id,
                "status": "idle",
                "completed": True,
                "elapsed_sec": 0.01,
                "last_assistant_message": "FINAL: (idle)",
            }
        session["running"] = False
        return {
            "ok": True,
            "session_id": session_id,
            "status": "idle",
            "completed": True,
            "elapsed_sec": 0.01,
            "last_assistant_message": f"FINAL: {session['prompt']}",
        }

    def start(self) -> None:
        if self._httpd is not None:
            return
        bridge = self
        handler = type("BoundMockHandler", (_MockHandler,), {"bridge": bridge})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        httpd.daemon_threads = True
        self._httpd = httpd
        self.port = int(httpd.server_address[1])
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread = thread
        thread.start()

    def stop(self) -> None:
        httpd = self._httpd
        thread = self._thread
        self._httpd = None
        self._thread = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if thread is not None:
            thread.join(timeout=5)

    def __enter__(self) -> "MockBridge":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()
