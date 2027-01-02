"""End-to-end tests: MCP stdio server subprocess <-> mock bridge over HTTP."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import Any

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from mock_bridge import MODEL_CATALOG, MockBridge  # noqa: E402
from test_codex_bridge import (  # noqa: E402
    ALT_MODEL,
    DEFAULT_CATALOG,
    DEFAULT_CONFIG,
    FAKE_CODEX,
    REAL_THREAD,
    SLASH_MODEL,
)

SERVER_PATH = TESTS_DIR.parent / "server" / "mcp_server.py"


class McpSession:
    """Interactive JSON-RPC client around the stdio server subprocess."""

    def __init__(
        self,
        config_path: Path | str | None,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        if config_path is None:
            env.pop("DSH_BRIDGE_CONFIG", None)
        else:
            env["DSH_BRIDGE_CONFIG"] = str(config_path)
        if extra_env:
            env.update({key: str(value) for key, value in extra_env.items()})
        self.process = subprocess.Popen(
            [sys.executable, str(SERVER_PATH)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
        assert self.process.stdin is not None
        assert self.process.stdout is not None
        assert self.process.stderr is not None
        self._stdout: queue.Queue[str | None] = queue.Queue()
        self._stderr_lines: list[str] = []
        self._next_id = 0
        self._threads = [
            threading.Thread(target=self._pump_stdout, daemon=True),
            threading.Thread(target=self._pump_stderr, daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def _pump_stdout(self) -> None:
        assert self.process.stdout is not None
        try:
            for line in self.process.stdout:
                self._stdout.put(line)
        finally:
            self._stdout.put(None)

    def _pump_stderr(self) -> None:
        assert self.process.stderr is not None
        for line in self.process.stderr:
            self._stderr_lines.append(line)

    @property
    def next_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def send_raw(self, line: str) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()

    def send_json(self, payload: Any) -> None:
        self.send_raw(json.dumps(payload, ensure_ascii=False))

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self.send_json(payload)

    def read_message(self, timeout: float = 20.0) -> Any:
        try:
            line = self._stdout.get(timeout=timeout)
        except queue.Empty as error:
            raise AssertionError(
                f"Timed out waiting for MCP stdout after {timeout}s; stderr={self.stderr_text()!r}"
            ) from error
        if line is None:
            raise AssertionError(
                f"MCP server closed stdout unexpectedly; stderr={self.stderr_text()!r}"
            )
        try:
            return json.loads(line)
        except json.JSONDecodeError as error:
            raise AssertionError(f"MCP server emitted non-JSON stdout line: {line!r}") from error

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        request_id: int | None = None,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        message_id = self.next_id if request_id is None else request_id
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": message_id, "method": method}
        if params is not None:
            payload["params"] = params
        self.send_json(payload)
        response = self.read_message(timeout=timeout)
        if not isinstance(response, dict):
            raise AssertionError(f"Expected a single JSON-RPC response, got {response!r}")
        if response.get("id") != message_id:
            raise AssertionError(f"Response id mismatch: expected {message_id}, got {response!r}")
        return response

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        return self.request(
            "tools/call",
            {"name": name, "arguments": {} if arguments is None else arguments},
            timeout=timeout,
        )

    def post_request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        request_id: int | None = None,
    ) -> int:
        message_id = self.next_id if request_id is None else request_id
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": message_id, "method": method}
        if params is not None:
            payload["params"] = params
        self.send_json(payload)
        return message_id

    def stderr_text(self) -> str:
        return "".join(self._stderr_lines)

    def close(self) -> None:
        if self.process.poll() is None:
            assert self.process.stdin is not None
            try:
                self.process.stdin.close()
            except OSError:
                pass
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        for thread in self._threads:
            thread.join(timeout=5)
        for stream in (self.process.stdout, self.process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


class McpBridgeE2ETests(unittest.TestCase):
    token = "e" * 64

    @classmethod
    def setUpClass(cls) -> None:
        cls.bridge = MockBridge(cls.token)
        cls.bridge.start()
        cls._tmp = tempfile.TemporaryDirectory()
        cls.config_path = Path(cls._tmp.name) / "commander-bridge.json"
        cls.config_path.write_text(
            json.dumps({"host": "127.0.0.1", "port": cls.bridge.port, "token": cls.token}),
            encoding="utf-8",
        )
        cls.mcp = McpSession(cls.config_path)
        init = cls.mcp.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "dsh-bridge-tests", "version": "0.4.1"},
            },
        )
        if "error" in init or init.get("result", {}).get("protocolVersion") != "2025-06-18":
            raise AssertionError(f"initialize failed: {init}")
        cls.mcp.notify("notifications/initialized", {})

    @classmethod
    def tearDownClass(cls) -> None:
        cls.mcp.close()
        stderr = cls.mcp.stderr_text()
        cls.bridge.stop()
        cls._tmp.cleanup()
        if McpBridgeE2ETests.token in stderr:
            raise AssertionError("The bridge token appeared on MCP stderr")

    def _tool_ok(self, name: str, arguments: dict[str, Any] | None = None) -> tuple[dict[str, Any], str]:
        response = self.mcp.call_tool(name, arguments)
        self.assertNotIn("error", response, f"Unexpected JSON-RPC error: {response}")
        result = response["result"]
        self.assertFalse(result.get("isError", False), f"Unexpected tool error: {result}")
        text = result["content"][0]["text"]
        self.assertIsInstance(text, str)
        return json.loads(text), text

    def _tool_error(self, name: str, arguments: dict[str, Any] | None = None) -> tuple[dict[str, Any], str]:
        response = self.mcp.call_tool(name, arguments)
        self.assertNotIn("error", response, f"Expected a tool result, got JSON-RPC error: {response}")
        result = response["result"]
        self.assertTrue(result.get("isError"), f"Expected isError=true, got: {result}")
        text = result["content"][0]["text"]
        self.assertIsInstance(text, str)
        return json.loads(text), text

    def _add_cleanup_session(
        self,
        session_id: str,
        workspace: str,
        updated_at: int,
        *,
        managed: bool = True,
        running: bool = False,
        title: str | None = None,
    ) -> None:
        self.bridge.sessions[session_id] = {
            "title": session_id if title is None else title,
            "workspace": workspace,
            "updated_at": updated_at,
            "prompt": None,
            "running": running,
        }
        if managed and session_id not in self.bridge.managed_session_ids:
            self.bridge.managed_session_ids.append(session_id)

    def _remember_cleanup_state(self) -> dict[str, Any]:
        return {
            "sessions": copy.deepcopy(self.bridge.sessions),
            "managed_session_ids": list(self.bridge.managed_session_ids),
            "policy": dict(self.bridge.policy),
            "cleanup_now": self.bridge.cleanup_now,
            "cleanup_delete_failures": dict(self.bridge.cleanup_delete_failures),
            "binding": dict(self.bridge._binding),
            "delete_unsupported": self.bridge.delete_unsupported,
        }

    def _restore_cleanup_state(self, state: dict[str, Any]) -> None:
        self.bridge._binding = dict(state["binding"])
        self.bridge.policy = dict(state["policy"])
        self.bridge.cleanup_now = state["cleanup_now"]
        self.bridge.cleanup_delete_failures = dict(state["cleanup_delete_failures"])
        self.bridge.delete_unsupported = state["delete_unsupported"]
        self.bridge.managed_session_ids = list(state["managed_session_ids"])
        self.bridge.sessions.clear()
        self.bridge.sessions.update(copy.deepcopy(state["sessions"]))

    def _seed_cleanup_sessions(self, prefix: str, workspace: str, now: int) -> dict[str, str]:
        day_ms = 86_400_000
        ids = {
            "keep_1": f"{prefix}-keep-1",
            "keep_2": f"{prefix}-keep-2",
            "keep_3": f"{prefix}-keep-3",
            "recent_overflow": f"{prefix}-recent-overflow",
            "old_1": f"{prefix}-old-1",
            "old_2": f"{prefix}-old-2",
            "bound": f"{prefix}-bound",
            "running": f"{prefix}-running",
            "unmanaged": f"{prefix}-unmanaged",
        }
        self._add_cleanup_session(ids["keep_1"], workspace, now - 1 * day_ms)
        self._add_cleanup_session(ids["keep_2"], workspace, now - 2 * day_ms)
        self._add_cleanup_session(ids["keep_3"], workspace, now - 3 * day_ms)
        self._add_cleanup_session(ids["recent_overflow"], workspace, now - 6 * day_ms)
        self._add_cleanup_session(
            ids["old_1"], workspace, now - 8 * day_ms, title=f"{prefix} old one"
        )
        self._add_cleanup_session(ids["old_2"], workspace, now - 10 * day_ms)
        self._add_cleanup_session(ids["bound"], workspace, now - 20 * day_ms)
        self._add_cleanup_session(ids["running"], workspace, now - 30 * day_ms, running=True)
        self._add_cleanup_session(
            ids["unmanaged"], workspace, now - 30 * day_ms, managed=False
        )
        return ids

    def _seed_stale_other_workspace(
        self, prefix: str, workspace: str, now: int
    ) -> list[str]:
        day_ms = 86_400_000
        ids: list[str] = []
        for index in range(1, 4):
            session_id = f"{prefix}-keep-{index}"
            self._add_cleanup_session(session_id, workspace, now - index * day_ms)
            ids.append(session_id)
        stale_id = f"{prefix}-old"
        self._add_cleanup_session(stale_id, workspace, now - 30 * day_ms)
        ids.append(stale_id)
        return ids

    def test_01_initialize_notifications_and_ping(self) -> None:
        response = self.mcp.request(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "dsh-bridge-tests", "version": "0.4.1"},
            },
        )
        self.assertNotIn("error", response)
        result = response["result"]
        self.assertEqual(result["protocolVersion"], "2025-03-26")
        self.assertEqual(result["serverInfo"], {"name": "dsh-bridge", "version": "0.4.1"})
        self.assertFalse(result["capabilities"]["tools"]["listChanged"])
        self.assertIn("dsh_list_workspaces", result["instructions"])
        self.assertIn("dsh_list_models", result["instructions"])
        self.assertIn("codex_list_models", result["instructions"])
        self.assertIn("--backend codex", result["instructions"])
        self.assertIn("wait_cli.py", result["instructions"])

        self.mcp.notify("notifications/initialized", {})
        response = self.mcp.request("ping")
        self.assertNotIn("error", response)
        self.assertEqual(response["result"], {})

    def test_02_tools_list(self) -> None:
        response = self.mcp.request("tools/list", {})
        self.assertNotIn("error", response)
        tools = response["result"]["tools"]
        self.assertEqual(
            [tool["name"] for tool in tools],
            [
                "dsh_health",
                "dsh_list_models",
                "dsh_list_sessions",
                "dsh_list_workspaces",
                "dsh_create_session",
                "dsh_get_binding",
                "dsh_bind_session",
                "dsh_set_session_model",
                "dsh_delete_session",
                "dsh_cleanup_sessions",
                "dsh_send_task",
                "dsh_wait_session",
                "codex_health",
                "codex_list_models",
                "codex_list_sessions",
                "codex_list_workspaces",
                "codex_create_session",
                "codex_get_binding",
                "codex_bind_session",
                "codex_set_session_model",
                "codex_delete_session",
                "codex_send_task",
                "codex_get_provider_policy",
                "codex_set_provider_policy",
                "codex_cleanup_sessions",
                "codex_wait_session",
            ],
        )
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertFalse(tool["inputSchema"]["additionalProperties"])
            self.assertIsInstance(tool["description"], str)
            self.assertTrue(tool["description"])

        send_schema = next(tool for tool in tools if tool["name"] == "dsh_send_task")["inputSchema"]
        self.assertEqual(set(send_schema["required"]), {"prompt"})
        self.assertFalse(send_schema["properties"]["wait"]["default"])
        self.assertEqual(send_schema["properties"]["timeout_sec"]["default"], 120.0)
        self.assertEqual(send_schema["properties"]["timeout_sec"]["minimum"], 0.1)
        self.assertEqual(send_schema["properties"]["timeout_sec"]["maximum"], 120.0)
        wait_schema = next(tool for tool in tools if tool["name"] == "dsh_wait_session")["inputSchema"]
        self.assertNotIn("required", wait_schema)
        self.assertEqual(wait_schema["properties"]["timeout_sec"]["maximum"], 120.0)
        set_model_schema = next(
            tool for tool in tools if tool["name"] == "dsh_set_session_model"
        )["inputSchema"]
        self.assertEqual(set_model_schema["required"], ["model"])
        self.assertEqual(
            set(set_model_schema["properties"]),
            {"session_id", "model", "provider", "reasoning_effort"},
        )
        cleanup_schema = next(
            tool for tool in tools if tool["name"] == "dsh_cleanup_sessions"
        )["inputSchema"]
        self.assertNotIn("required", cleanup_schema)
        self.assertEqual(
            cleanup_schema["allOf"],
            [
                {
                    "if": {
                        "properties": {"dry_run": {"const": False}},
                        "required": ["dry_run"],
                    },
                    "then": {"required": ["confirmed_session_ids"]},
                }
            ],
        )
        self.assertEqual(
            set(cleanup_schema["properties"]),
            {"dry_run", "workspace", "confirmed_session_ids"},
        )
        self.assertIs(cleanup_schema["properties"]["dry_run"]["default"], True)
        self.assertEqual(cleanup_schema["properties"]["confirmed_session_ids"]["type"], "array")
        self.assertNotIn(self.token, json.dumps(tools, ensure_ascii=False))

    def test_03_health(self) -> None:
        payload, text = self._tool_ok("dsh_health")
        self.assertEqual(
            payload,
            {
                "ok": True,
                "version": "0.4.1",
                "pid": 1234,
                "port": self.bridge.port,
                "uptime_sec": 42,
            },
        )
        self.assertNotIn(self.token, text)
        calls = [call for call in self.bridge.calls if call["method"] == "GET" and call["path"] == "/health"]
        self.assertEqual(len(calls), 1)

    def test_04_list_sessions(self) -> None:
        payload, text = self._tool_ok("dsh_list_sessions")
        self.assertEqual(payload["ok"], True)
        ids = [session["id"] for session in payload["sessions"]]
        self.assertIn("s1", ids)
        self.assertIn("busy", ids)
        for session in payload["sessions"]:
            self.assertEqual(
                set(session),
                {
                    "id",
                    "title",
                    "workspace",
                    "status",
                    "updated_at",
                    "model",
                    "model_provider",
                    "reasoning_effort",
                    "current_task_preview",
                },
            )
            self.assertIn(session["status"], {"idle", "running"})
        self.assertNotIn(self.token, text)

    def test_05_send_task_wait_completes(self) -> None:
        prompt = "请实现功能甲\n并运行全部测试"
        payload, text = self._tool_ok(
            "dsh_send_task",
            {"session_id": "s1", "prompt": prompt, "wait": True, "timeout_sec": 5},
        )
        self.assertEqual(payload["ok"], True)
        self.assertEqual(payload["session_id"], "s1")
        self.assertEqual(payload["status"], "idle")
        self.assertEqual(payload["completed"], True)
        self.assertEqual(payload["last_assistant_message"], f"FINAL: {prompt}")
        self.assertTrue(payload["turn_id"].startswith("turn-s1-"))
        self.assertNotIn(self.token, text)

        send_calls = [call for call in self.bridge.calls if call["path"] == "/sessions/s1/send"]
        wait_calls = [call for call in self.bridge.calls if call["path"] == "/sessions/s1/wait"]
        self.assertEqual(len(send_calls), 1)
        self.assertEqual(send_calls[0]["body"], {"prompt": prompt})
        self.assertEqual(len(wait_calls), 1)
        self.assertEqual(wait_calls[0]["query"], {"timeout_sec": "5"})

    def test_06_send_task_wait_false_then_wait_session(self) -> None:
        prompt = "快速任务"
        payload, _ = self._tool_ok(
            "dsh_send_task",
            {"session_id": "quick", "prompt": prompt, "wait": False},
        )
        self.assertEqual(payload["status"], "running")
        self.assertEqual(payload["ok"], True)
        self.assertTrue(payload["turn_id"].startswith("turn-quick-"))
        # wait=false must not block on /wait.
        quick_waits_before = [call for call in self.bridge.calls if call["path"] == "/sessions/quick/wait"]
        self.assertEqual(quick_waits_before, [])

        waited, _ = self._tool_ok("dsh_wait_session", {"session_id": "quick", "timeout_sec": 2})
        self.assertEqual(waited["ok"], True)
        self.assertEqual(waited["status"], "idle")
        self.assertEqual(waited["completed"], True)
        self.assertEqual(waited["last_assistant_message"], f"FINAL: {prompt}")
        send_calls = [call for call in self.bridge.calls if call["path"] == "/sessions/quick/send"]
        wait_calls = [call for call in self.bridge.calls if call["path"] == "/sessions/quick/wait"]
        self.assertEqual(len(send_calls), 1)
        self.assertEqual(len(wait_calls), 1)
        self.assertEqual(wait_calls[0]["query"], {"timeout_sec": "2"})

    def test_07_wait_timeout_is_not_error_and_never_sends(self) -> None:
        payload, _ = self._tool_ok("dsh_wait_session", {"session_id": "slow", "timeout_sec": 0.5})
        self.assertEqual(payload["ok"], True)
        self.assertEqual(payload["status"], "running")
        self.assertIs(payload["completed"], False)
        self.assertIs(payload["timed_out"], True)
        self.assertEqual(payload["session_id"], "slow")
        sends_to_slow = [call for call in self.bridge.calls if call["path"] == "/sessions/slow/send"]
        self.assertEqual(sends_to_slow, [])
        wait_calls = [call for call in self.bridge.calls if call["path"] == "/sessions/slow/wait"]
        self.assertEqual(wait_calls[-1]["query"], {"timeout_sec": "0.5"})

    def test_08_input_required_is_reported_not_completed(self) -> None:
        payload, _ = self._tool_ok(
            "dsh_send_task",
            {"session_id": "ask", "prompt": "需要审批的任务", "wait": True, "timeout_sec": 2},
        )
        self.assertEqual(payload["ok"], True)
        self.assertEqual(payload["status"], "running")
        self.assertIs(payload["completed"], False)
        self.assertIs(payload["timed_out"], False)
        self.assertIs(payload["input_required"], True)
        self.assertEqual(payload["pending_input"], ["approval"])

    def test_09_busy_and_missing_sessions_are_tool_errors(self) -> None:
        busy_payload, busy_text = self._tool_error(
            "dsh_send_task",
            {"session_id": "busy", "prompt": "should conflict", "wait": True},
        )
        self.assertEqual(busy_payload["ok"], False)
        self.assertEqual(busy_payload["error"], "SESSION_BUSY")
        self.assertIn("HTTP 409", busy_payload["message"])
        self.assertNotIn(self.token, busy_text)

        missing_payload, missing_text = self._tool_error(
            "dsh_send_task",
            {"session_id": "does-not-exist", "prompt": "hello"},
        )
        self.assertEqual(missing_payload["ok"], False)
        self.assertEqual(missing_payload["error"], "SESSION_NOT_FOUND")
        self.assertNotIn(self.token, missing_text)

        wait_payload, _ = self._tool_error("dsh_wait_session", {"session_id": "does-not-exist", "timeout_sec": 1})
        self.assertEqual(wait_payload["ok"], False)
        self.assertIn(wait_payload["error"], {"NOT_FOUND", "SESSION_NOT_FOUND"})
        self.assertEqual(
            [call for call in self.bridge.calls if call["path"] == "/sessions/does-not-exist/send"],
            [{"method": "POST", "path": "/sessions/does-not-exist/send", "query": {}, "body": {"prompt": "hello"}}],
        )

    def test_10_leaky_output_is_redacted(self) -> None:
        payload, text = self._tool_ok(
            "dsh_send_task",
            {"session_id": "leak", "prompt": "show me the token", "wait": True, "timeout_sec": 2},
        )
        self.assertEqual(payload["status"], "idle")
        self.assertEqual(payload["completed"], True)
        self.assertEqual(payload["last_assistant_message"], "FINAL: token=[REDACTED]")
        self.assertNotIn(self.token, text)
        self.assertNotIn(self.token, json.dumps(payload, ensure_ascii=False))

    def test_11_protocol_and_argument_errors(self) -> None:
        unknown_tool = self.mcp.call_tool("dsh_unknown", {})
        self.assertEqual(unknown_tool["error"]["code"], -32602)

        missing_arg = self.mcp.call_tool("dsh_send_task", {"session_id": "s1"})
        self.assertEqual(missing_arg["error"]["code"], -32602)
        extra_arg = self.mcp.call_tool("dsh_health", {"x": 1})
        self.assertEqual(extra_arg["error"]["code"], -32602)
        bad_timeout = self.mcp.call_tool(
            "dsh_wait_session",
            {"session_id": "s1", "timeout_sec": 0},
        )
        self.assertEqual(bad_timeout["error"]["code"], -32602)
        bad_wait = self.mcp.call_tool(
            "dsh_send_task",
            {"session_id": "s1", "prompt": "x", "wait": "yes"},
        )
        self.assertEqual(bad_wait["error"]["code"], -32602)
        bad_name = self.mcp.request("tools/call", {"arguments": {}})
        self.assertEqual(bad_name["error"]["code"], -32602)

        unknown_method = self.mcp.request("no/such/method")
        self.assertEqual(unknown_method["error"]["code"], -32601)

        self.mcp.send_json({"jsonrpc": "1.0", "id": 999, "method": "ping"})
        invalid_request = self.mcp.read_message()
        self.assertEqual(invalid_request["error"]["code"], -32600)

        self.mcp.send_raw("{this is not json")
        parse_error = self.mcp.read_message()
        self.assertIsNone(parse_error["id"])
        self.assertEqual(parse_error["error"]["code"], -32700)

        self.mcp.send_json([
            {"jsonrpc": "2.0", "id": 1001, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 1002, "method": "tools/list"},
        ])
        batch = self.mcp.read_message()
        self.assertIsInstance(batch, list)
        self.assertEqual([entry["id"] for entry in batch], [1001, 1002])
        self.assertEqual(batch[0]["result"], {})
        self.assertEqual(
            [tool["name"] for tool in batch[1]["result"]["tools"]],
            [
                "dsh_health",
                "dsh_list_models",
                "dsh_list_sessions",
                "dsh_list_workspaces",
                "dsh_create_session",
                "dsh_get_binding",
                "dsh_bind_session",
                "dsh_set_session_model",
                "dsh_delete_session",
                "dsh_cleanup_sessions",
                "dsh_send_task",
                "dsh_wait_session",
                "codex_health",
                "codex_list_models",
                "codex_list_sessions",
                "codex_list_workspaces",
                "codex_create_session",
                "codex_get_binding",
                "codex_bind_session",
                "codex_set_session_model",
                "codex_delete_session",
                "codex_send_task",
                "codex_get_provider_policy",
                "codex_set_provider_policy",
                "codex_cleanup_sessions",
                "codex_wait_session",
            ],
        )

        self.mcp.send_json([])
        empty_batch = self.mcp.read_message()
        self.assertEqual(empty_batch["error"]["code"], -32600)

        # Pipeline remains usable after all protocol errors.
        ping = self.mcp.request("ping")
        self.assertEqual(ping["result"], {})

    def test_12_config_and_auth_failures_are_sanitized_tool_errors(self) -> None:
        missing = McpSession(Path(self._tmp.name) / "missing.json")
        try:
            response = missing.call_tool("dsh_health")
            result = response["result"]
            self.assertTrue(result.get("isError"))
            payload = json.loads(result["content"][0]["text"])
            self.assertEqual(payload["error"], "BRIDGE_CONFIG_ERROR")
            self.assertIn("not found", payload["message"])
            self.assertNotIn(self.token, result["content"][0]["text"])
        finally:
            missing.close()

        bad_host_path = Path(self._tmp.name) / "bad-host.json"
        bad_host_token = "b" * 64
        bad_host_path.write_text(
            json.dumps({"host": "0.0.0.0", "port": self.bridge.port, "token": bad_host_token}),
            encoding="utf-8",
        )
        bad_host = McpSession(bad_host_path)
        try:
            response = bad_host.call_tool("dsh_health")
            result = response["result"]
            self.assertTrue(result.get("isError"))
            payload = json.loads(result["content"][0]["text"])
            self.assertEqual(payload["error"], "BRIDGE_CONFIG_ERROR")
            self.assertIn("loopback", payload["message"])
            self.assertNotIn(bad_host_token, result["content"][0]["text"])
        finally:
            bad_host.close()

        wrong_token_path = Path(self._tmp.name) / "wrong-token.json"
        wrong_token = "w" * 64
        wrong_token_path.write_text(
            json.dumps({"host": "127.0.0.1", "port": self.bridge.port, "token": wrong_token}),
            encoding="utf-8",
        )
        wrong = McpSession(wrong_token_path)
        try:
            response = wrong.call_tool("dsh_health")
            result = response["result"]
            self.assertTrue(result.get("isError"))
            payload = json.loads(result["content"][0]["text"])
            self.assertEqual(payload["error"], "UNAUTHORIZED")
            self.assertIn("HTTP 401", payload["message"])
            self.assertNotIn(wrong_token, result["content"][0]["text"])
        finally:
            wrong.close()

    def test_13_wait_failure_after_send_mentions_accepted_turn(self) -> None:
        payload, text = self._tool_error(
            "dsh_send_task",
            {"session_id": "flaky", "prompt": "do not duplicate this", "wait": True, "timeout_sec": 2},
        )
        self.assertEqual(payload["ok"], False)
        self.assertEqual(payload["error"], "TEMPORARY_FAILURE")
        self.assertIs(payload["send_accepted"], True)
        self.assertEqual(payload["session_id"], "flaky")
        self.assertTrue(payload["turn_id"].startswith("turn-flaky-"))
        self.assertIn("Do not send the task again", payload["message"])
        self.assertIn("dsh_wait_session", payload["message"])
        self.assertNotIn(self.token, text)

        sends = [call for call in self.bridge.calls if call["path"] == "/sessions/flaky/send"]
        self.assertEqual(len(sends), 1)
        waited, _ = self._tool_ok("dsh_wait_session", {"session_id": "flaky", "timeout_sec": 2})
        self.assertEqual(waited["completed"], True)
        self.assertEqual(waited["last_assistant_message"], "FINAL: do not duplicate this")
        sends_after = [call for call in self.bridge.calls if call["path"] == "/sessions/flaky/send"]
        self.assertEqual(len(sends_after), 1)

    def test_14_workspaces_and_filtered_sessions(self) -> None:
        workspaces_payload, workspaces_text = self._tool_ok("dsh_list_workspaces")
        self.assertIs(workspaces_payload["ok"], True)
        by_path = {item["path"]: item for item in workspaces_payload["workspaces"]}
        self.assertIn("C:/workspace/sample", by_path)
        slow_group = by_path["C:/workspace/slow"]
        self.assertEqual(slow_group["session_count"], 2)
        self.assertEqual(slow_group["name"], "slow")
        self.assertGreaterEqual(slow_group["last_updated_at"], 1_700_000_000_000)
        self.assertNotIn(self.token, workspaces_text)

        filtered, filtered_text = self._tool_ok("dsh_list_sessions", {"workspace": "C:/workspace/sample"})
        self.assertEqual([row["id"] for row in filtered["sessions"]], ["s1"])
        filtered_calls = [
            call
            for call in self.bridge.calls
            if call["method"] == "GET" and call["path"] == "/sessions" and call["query"].get("workspace") == "C:/workspace/sample"
        ]
        self.assertTrue(filtered_calls)
        self.assertNotIn(self.token, filtered_text)

    def test_15_binding_get_put_and_bound_default_send(self) -> None:
        initial, _ = self._tool_ok("dsh_get_binding")
        self.assertIs(initial["ok"], True)
        self.assertIsNone(initial["default_session_id"])

        bound, bound_text = self._tool_ok("dsh_bind_session", {"session_id": "quick", "workspace": "C:/workspace/quick"})
        self.assertEqual(bound["default_session_id"], "quick")
        self.assertEqual(bound["default_workspace"], "C:/workspace/quick")
        self.assertNotIn(self.token, bound_text)
        self.assertEqual(self.bridge._binding["default_session_id"], "quick")

        current, _ = self._tool_ok("dsh_get_binding")
        self.assertEqual(current["default_session_id"], "quick")

        # session_id omitted: both send and wait use the persisted default binding.
        prompt = "默认绑定派单"
        sent, _ = self._tool_ok("dsh_send_task", {"prompt": prompt})
        self.assertEqual(sent["session_id"], "quick")
        self.assertEqual(sent["status"], "running")
        waited, _ = self._tool_ok("dsh_wait_session", {"timeout_sec": 2})
        self.assertEqual(waited["session_id"], "quick")
        self.assertIs(waited["completed"], True)
        self.assertEqual(waited["last_assistant_message"], f"FINAL: {prompt}")

        mismatch, mismatch_text = self._tool_error(
            "dsh_bind_session",
            {"session_id": "quick", "workspace": "C:/workspace/sample"},
        )
        self.assertEqual(mismatch["error"], "WORKSPACE_MISMATCH")
        self.assertNotIn(self.token, mismatch_text)

        missing, _ = self._tool_error("dsh_bind_session", {"session_id": "no-such-session"})
        self.assertEqual(missing["error"], "SESSION_NOT_FOUND")

        # Clear through the REST contract, then prove there is no implicit binding.
        self.bridge._binding = {"default_workspace": None, "default_session_id": None}
        unbound, _ = self._tool_ok("dsh_get_binding")
        self.assertIsNone(unbound["default_session_id"])
        no_binding, no_binding_text = self._tool_error("dsh_wait_session", {"timeout_sec": 1})
        self.assertEqual(no_binding["error"], "NO_BOUND_SESSION")
        self.assertNotIn(self.token, no_binding_text)

    def test_16_create_session_with_title_and_bind_false(self) -> None:
        created, created_text = self._tool_ok(
            "dsh_create_session",
            {"workspace": "C:/workspace/new-project", "title": "  新建会话  ", "bind": False},
        )
        self.assertEqual(created["workspace"], "C:/workspace/new-project")
        self.assertEqual(created["title"], "新建会话")
        self.assertEqual(created["status"], "idle")
        self.assertIs(created["bound"], False)
        self.assertTrue(created["session_id"].startswith("created-"))
        self.assertNotIn(self.token, created_text)
        self.assertIsNone(self.bridge._binding["default_session_id"])

    def test_17_create_session_default_bind_persists(self) -> None:
        created, _ = self._tool_ok(
            "dsh_create_session",
            {"workspace": "C:/workspace/bound-project", "title": "Bound task"},
        )
        self.assertIs(created["bound"], True)
        self.assertEqual(created["default_session_id"], created["session_id"])
        self.assertEqual(created["default_workspace"], "C:/workspace/bound-project")
        binding, _ = self._tool_ok("dsh_get_binding")
        self.assertEqual(binding["default_session_id"], created["session_id"])
        self.bridge._binding = {"default_workspace": None, "default_session_id": None}

    def test_18_create_then_bind_failure_is_recoverable_without_recreating(self) -> None:
        self.bridge.fail_bind = True
        try:
            payload, text = self._tool_error(
                "dsh_create_session",
                {"workspace": "C:/workspace/bind-fail", "title": "Created but unbound"},
            )
        finally:
            self.bridge.fail_bind = False
        self.assertEqual(payload["error"], "BINDING_FAILURE")
        self.assertIs(payload["session_created"], True)
        session_id = payload["session_id"]
        self.assertIsInstance(session_id, str)
        self.assertNotIn(self.token, text)

        bound, _ = self._tool_ok("dsh_bind_session", {"session_id": session_id})
        self.assertEqual(bound["default_session_id"], session_id)
        self.bridge._binding = {"default_workspace": None, "default_session_id": None}

    def test_19_send_task_defaults_to_no_wait_and_tools_do_not_block_each_other(self) -> None:
        # Default wait=false: the send must return without issuing /wait.
        prompt = "后台长任务"
        quick_waits_before = [call for call in self.bridge.calls if call["path"] == "/sessions/quick/wait"]
        sent, _ = self._tool_ok("dsh_send_task", {"session_id": "quick", "prompt": prompt})
        self.assertEqual(sent["status"], "running")
        quick_waits = [call for call in self.bridge.calls if call["path"] == "/sessions/quick/wait"]
        self.assertEqual(len(quick_waits), len(quick_waits_before))

        # A blocking dsh_wait_session must not prevent the health tool from answering.
        hold_id = self.mcp.post_request(
            "tools/call",
            {"name": "dsh_wait_session", "arguments": {"session_id": "hold", "timeout_sec": 5}},
        )
        health_id = self.mcp.post_request(
            "tools/call",
            {"name": "dsh_health", "arguments": {}},
        )
        responses: dict[int, dict[str, Any]] = {}
        health_elapsed: float | None = None
        started = time.monotonic()
        deadline = started + 5.0
        while len(responses) < 2 and time.monotonic() < deadline:
            message = self.mcp.read_message(timeout=max(0.1, deadline - time.monotonic()))
            self.assertIsInstance(message, dict)
            response_id = message.get("id")
            self.assertIn(response_id, {hold_id, health_id})
            self.assertNotIn(response_id, responses)
            responses[response_id] = message
            if response_id == health_id:
                health_elapsed = time.monotonic() - started
        self.assertEqual(set(responses), {hold_id, health_id})
        self.assertIsNotNone(health_elapsed)
        self.assertLess(health_elapsed, 0.5)
        self.assertIn("result", responses[health_id])
        self.assertIn("result", responses[hold_id])

        # A slow call must not corrupt or interleave JSON lines from other workers.
        burst_ids = [
            self.mcp.post_request("tools/call", {"name": "dsh_health", "arguments": {}})
            for _ in range(6)
        ]
        seen: set[int] = set()
        deadline = time.monotonic() + 5.0
        while len(seen) < len(burst_ids) and time.monotonic() < deadline:
            message = self.mcp.read_message(timeout=max(0.1, deadline - time.monotonic()))
            self.assertIsInstance(message, dict)
            self.assertIn(message.get("id"), burst_ids)
            self.assertIn("result", message)
            seen.add(message["id"])
        self.assertEqual(seen, set(burst_ids))

        waited, _ = self._tool_ok("dsh_wait_session", {"session_id": "quick", "timeout_sec": 2})
        self.assertIs(waited["completed"], True)
        self.assertEqual(waited["last_assistant_message"], f"FINAL: {prompt}")

    def test_20_wait_cli_completes_in_120_second_segments_and_redacts(self) -> None:
        wait_cli = SERVER_PATH.parent / "wait_cli.py"
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["DSH_BRIDGE_CONFIG"] = str(self.config_path)
        self.bridge._binding = {"default_workspace": None, "default_session_id": "segment"}
        self.bridge.sessions["segment"]["timeouts_before_completion"] = 1
        self.bridge.sessions["segment"]["running"] = False
        completed = subprocess.run(
            [sys.executable, str(wait_cli), "--timeout", "3600"],
            text=True,
            encoding="utf-8",
            capture_output=True,
            env=env,
            timeout=15,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertIs(payload["completed"], True)
        self.assertEqual(payload["session_id"], "segment")
        self.assertEqual(payload["segments"], 2)
        self.assertGreaterEqual(payload["total_elapsed_sec"], 0)
        segment_waits = [
            call for call in self.bridge.calls if call["path"] == "/sessions/segment/wait"
        ]
        self.assertEqual([call["query"]["timeout_sec"] for call in segment_waits[-2:]], ["120", "120"])

        leak = subprocess.run(
            [sys.executable, str(wait_cli), "--session", "leak", "--timeout", "5"],
            text=True,
            encoding="utf-8",
            capture_output=True,
            env=env,
            timeout=15,
        )
        self.assertEqual(leak.returncode, 0, leak.stderr)
        self.assertNotIn(self.token, leak.stdout)
        leak_payload = json.loads(leak.stdout)
        self.assertEqual(leak_payload["last_assistant_message"], "FINAL: token=[REDACTED]")
        self.bridge._binding = {"default_workspace": None, "default_session_id": None}

    def test_21_wait_cli_stops_on_input_required(self) -> None:
        wait_cli = SERVER_PATH.parent / "wait_cli.py"
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["DSH_BRIDGE_CONFIG"] = str(self.config_path)
        ask_waits_before = [call for call in self.bridge.calls if call["path"] == "/sessions/ask/wait"]
        blocked = subprocess.run(
            [sys.executable, str(wait_cli), "--session", "ask", "--timeout", "3600"],
            text=True,
            encoding="utf-8",
            capture_output=True,
            env=env,
            timeout=15,
        )
        self.assertEqual(blocked.returncode, 2, blocked.stderr)
        payload = json.loads(blocked.stdout)
        self.assertIs(payload["input_required"], True)
        self.assertIs(payload["completed"], False)
        ask_waits_after = [call for call in self.bridge.calls if call["path"] == "/sessions/ask/wait"]
        self.assertEqual(len(ask_waits_after) - len(ask_waits_before), 1)

    def test_22_create_title_failure_returns_created_session_for_binding(self) -> None:
        creates_before = self.bridge._created_counter
        self.bridge.fail_create_title = True
        try:
            payload, text = self._tool_error(
                "dsh_create_session",
                {"workspace": "C:/workspace/title-fail", "title": "Create then title fails"},
            )
        finally:
            self.bridge.fail_create_title = False
        self.assertEqual(payload["error"], "INVALID_TITLE")
        self.assertIs(payload["session_created"], True)
        session_id = payload["session_id"]
        self.assertIsInstance(session_id, str)
        self.assertEqual(payload["workspace"], "C:/workspace/title-fail")
        self.assertNotIn(self.token, text)
        self.assertEqual(self.bridge._created_counter, creates_before + 1)
        self.assertIsNone(self.bridge._binding["default_session_id"])

        bound, _ = self._tool_ok("dsh_bind_session", {"session_id": session_id})
        self.assertEqual(bound["default_session_id"], session_id)
        self.bridge._binding = {"default_workspace": None, "default_session_id": None}

    def test_23_list_models_returns_only_bridge_catalog_metadata(self) -> None:
        payload, text = self._tool_ok("dsh_list_models")
        self.assertIs(payload["ok"], True)
        self.assertEqual(payload["models"], MODEL_CATALOG)
        self.assertEqual([model["id"] for model in payload["models"]], ["model-a", "model-b"])
        for model in payload["models"]:
            self.assertEqual(
                set(model),
                {
                    "id",
                    "name",
                    "provider",
                    "provider_name",
                    "reasoning_efforts",
                    "default_reasoning_effort",
                    "is_default",
                },
            )
        self.assertNotIn(self.token, text)
        model_calls = [
            call for call in self.bridge.calls if call["method"] == "GET" and call["path"] == "/models"
        ]
        self.assertEqual(len(model_calls), 1)

    def test_24_create_with_model_and_switch_bound_session_model(self) -> None:
        created, created_text = self._tool_ok(
            "dsh_create_session",
            {
                "workspace": "C:/workspace/model-project",
                "title": "Model selection session",
                "model": "model-a",
                "reasoning_effort": "high",
                "bind": False,
            },
        )
        self.assertEqual(created["model"], "model-a")
        self.assertEqual(created["model_provider"], "main")
        self.assertEqual(created["reasoning_effort"], "high")
        self.assertEqual(created["status"], "idle")
        self.assertIs(created["bound"], False)
        self.assertNotIn(self.token, created_text)
        session_id = created["session_id"]
        self.assertEqual(self.bridge.sessions[session_id]["model"], "model-a")
        self.assertEqual(self.bridge.sessions[session_id]["reasoning_effort"], "high")
        create_calls = [
            call
            for call in self.bridge.calls
            if call["method"] == "POST" and call["path"] == "/sessions"
        ]
        self.assertEqual(create_calls[-1]["body"]["model"], "model-a")
        self.assertEqual(create_calls[-1]["body"]["reasoning_effort"], "high")

        bound, _ = self._tool_ok("dsh_bind_session", {"session_id": session_id})
        self.assertEqual(bound["default_session_id"], session_id)
        switched, switched_text = self._tool_ok(
            "dsh_set_session_model",
            {"model": "model-b"},
        )
        self.assertEqual(switched["ok"], True)
        self.assertEqual(switched["session_id"], session_id)
        self.assertEqual(switched["model"], "model-b")
        self.assertEqual(switched["reasoning_effort"], None)
        self.assertNotIn(self.token, switched_text)
        self.assertEqual(self.bridge.sessions[session_id]["model"], "model-b")
        put_calls = [
            call
            for call in self.bridge.calls
            if call["method"] == "PUT" and call["path"] == f"/sessions/{session_id}/model"
        ]
        self.assertEqual(len(put_calls), 1)
        self.assertEqual(put_calls[0]["body"], {"model": "model-b"})

        explicit, _ = self._tool_ok(
            "dsh_set_session_model",
            {"session_id": session_id, "model": "model-a", "reasoning_effort": "low"},
        )
        self.assertEqual(explicit["model"], "model-a")
        self.assertEqual(explicit["reasoning_effort"], "low")
        self.assertEqual(self.bridge.sessions[session_id]["reasoning_effort"], "low")
        self.bridge._binding = {"default_workspace": None, "default_session_id": None}

        listed, _ = self._tool_ok("dsh_list_sessions", {"workspace": "C:/workspace/model-project"})
        row = next(item for item in listed["sessions"] if item["id"] == session_id)
        self.assertEqual(row["model"], "model-a")
        self.assertEqual(row["model_provider"], "main")
        self.assertEqual(row["reasoning_effort"], "low")
        self.assertEqual(row["current_task_preview"], "")

        all_sessions, _ = self._tool_ok("dsh_list_sessions")
        s1_row = next(item for item in all_sessions["sessions"] if item["id"] == "s1")
        self.assertEqual(s1_row["current_task_preview"], "请实现功能甲")

    def test_25_model_errors_and_argument_validation(self) -> None:
        busy, busy_text = self._tool_error(
            "dsh_set_session_model",
            {"session_id": "busy", "model": "model-a"},
        )
        self.assertEqual(busy["error"], "SESSION_BUSY")
        self.assertIn("HTTP 409", busy["message"])
        self.assertNotIn(self.token, busy_text)
        self.assertIsNone(self.bridge.sessions["busy"].get("model"))

        missing_model, missing_model_text = self._tool_error(
            "dsh_set_session_model",
            {"session_id": "s1", "model": "does-not-exist"},
        )
        self.assertEqual(missing_model["error"], "MODEL_NOT_FOUND")
        self.assertIn("HTTP 404", missing_model["message"])
        self.assertNotIn(self.token, missing_model_text)

        missing_session, _ = self._tool_error(
            "dsh_set_session_model",
            {"session_id": "does-not-exist", "model": "model-a"},
        )
        self.assertEqual(missing_session["error"], "SESSION_NOT_FOUND")

        unsupported_effort, _ = self._tool_error(
            "dsh_set_session_model",
            {"session_id": "s1", "model": "model-b", "reasoning_effort": "high"},
        )
        self.assertEqual(unsupported_effort["error"], "REASONING_EFFORT_NOT_SUPPORTED")
        self.assertIn("HTTP 400", unsupported_effort["message"])

        created_before = self.bridge._created_counter
        unknown_create, unknown_create_text = self._tool_error(
            "dsh_create_session",
            {"workspace": "C:/workspace/unknown-model", "model": "does-not-exist"},
        )
        self.assertEqual(unknown_create["error"], "MODEL_NOT_FOUND")
        self.assertNotIn(self.token, unknown_create_text)
        self.assertEqual(self.bridge._created_counter, created_before)

        effort_without_model = self.mcp.call_tool(
            "dsh_create_session",
            {"workspace": "C:/workspace/unknown-model", "reasoning_effort": "high"},
        )
        self.assertEqual(effort_without_model["error"]["code"], -32602)
        missing_required_model = self.mcp.call_tool(
            "dsh_set_session_model",
            {"session_id": "s1"},
        )
        self.assertEqual(missing_required_model["error"]["code"], -32602)

        invalid_effort_create, _ = self._tool_error(
            "dsh_create_session",
            {
                "workspace": "C:/workspace/unknown-model",
                "model": "model-b",
                "reasoning_effort": "high",
            },
        )
        self.assertEqual(invalid_effort_create["error"], "REASONING_EFFORT_NOT_SUPPORTED")
        self.assertEqual(self.bridge._created_counter, created_before)

    def test_26_provider_disambiguates_duplicate_model_ids(self) -> None:
        duplicate = {
            "id": "model-a",
            "name": "Alpha Alt",
            "provider": "alt",
            "provider_name": "Alt Provider",
            "reasoning_efforts": [{"id": "low", "name": "Low"}],
            "default_reasoning_effort": None,
            "is_default": False,
        }
        created, _ = self._tool_ok(
            "dsh_create_session",
            {"workspace": "C:/workspace/provider", "title": "Provider session", "bind": False},
        )
        session_id = created["session_id"]
        alt_session_id: str | None = None
        try:
            self.bridge.model_catalog.append(duplicate)
            ambiguous_switch, ambiguous_text = self._tool_error(
                "dsh_set_session_model",
                {"session_id": session_id, "model": "model-a", "reasoning_effort": "low"},
            )
            self.assertEqual(ambiguous_switch["error"], "MODEL_AMBIGUOUS")
            self.assertIn("HTTP 400", ambiguous_switch["message"])
            self.assertNotIn(self.token, ambiguous_text)
            self.assertEqual(self.bridge.sessions[session_id]["model_provider"], "main")

            creates_before = self.bridge._created_counter
            ambiguous_create, _ = self._tool_error(
                "dsh_create_session",
                {
                    "workspace": "C:/workspace/provider",
                    "title": "Must not be created",
                    "model": "model-a",
                    "bind": False,
                },
            )
            self.assertEqual(ambiguous_create["error"], "MODEL_AMBIGUOUS")
            self.assertEqual(self.bridge._created_counter, creates_before)

            explicit, explicit_text = self._tool_ok(
                "dsh_set_session_model",
                {
                    "session_id": session_id,
                    "model": "model-a",
                    "provider": "alt",
                    "reasoning_effort": "low",
                },
            )
            self.assertEqual(explicit["model_provider"], "alt")
            self.assertEqual(explicit["reasoning_effort"], "low")
            self.assertNotIn(self.token, explicit_text)
            put_calls = [
                call
                for call in self.bridge.calls
                if call["method"] == "PUT" and call["path"] == f"/sessions/{session_id}/model"
            ]
            self.assertEqual(
                put_calls[-1]["body"],
                {"model": "model-a", "provider": "alt", "reasoning_effort": "low"},
            )

            wrong_provider, _ = self._tool_error(
                "dsh_set_session_model",
                {"session_id": session_id, "model": "model-a", "provider": "missing"},
            )
            self.assertEqual(wrong_provider["error"], "MODEL_NOT_FOUND")
            self.assertIn("HTTP 404", wrong_provider["message"])

            alt_created, _ = self._tool_ok(
                "dsh_create_session",
                {
                    "workspace": "C:/workspace/provider",
                    "title": "Alt provider session",
                    "model": "model-a",
                    "provider": "alt",
                    "reasoning_effort": "low",
                    "bind": False,
                },
            )
            alt_session_id = alt_created["session_id"]
            self.assertEqual(alt_created["model_provider"], "alt")
            self.assertEqual(self.bridge.sessions[alt_session_id]["model_provider"], "alt")
            create_calls = [
                call
                for call in self.bridge.calls
                if call["method"] == "POST" and call["path"] == "/sessions"
            ]
            self.assertEqual(create_calls[-1]["body"]["provider"], "alt")
            self.assertEqual(create_calls[-1]["body"]["reasoning_effort"], "low")

            provider_without_model = self.mcp.call_tool(
                "dsh_create_session",
                {"workspace": "C:/workspace/provider", "provider": "alt"},
            )
            self.assertEqual(provider_without_model["error"]["code"], -32602)
        finally:
            self.bridge.model_catalog = [
                model
                for model in self.bridge.model_catalog
                if not (model["id"] == "model-a" and model["provider"] == "alt")
            ]
            for cleanup_id in (session_id, alt_session_id):
                if cleanup_id is not None:
                    self.bridge.sessions.pop(cleanup_id, None)

    def test_27_delete_session_guards_and_error_propagation(self) -> None:
        self.bridge._binding = {"default_workspace": None, "default_session_id": None}
        created, _ = self._tool_ok(
            "dsh_create_session",
            {"workspace": "C:/workspace/delete", "title": "Delete me", "bind": False},
        )
        session_id = created["session_id"]
        bound_session_id: str | None = None
        try:
            missing_argument = self.mcp.call_tool("dsh_delete_session", {})
            self.assertEqual(missing_argument["error"]["code"], -32602)

            payload, text = self._tool_ok("dsh_delete_session", {"session_id": session_id})
            self.assertEqual(
                payload,
                {"ok": True, "session_id": session_id, "deleted_session_ids": [session_id]},
            )
            self.assertNotIn(self.token, text)
            self.assertNotIn(session_id, self.bridge.sessions)
            delete_calls = [
                call
                for call in self.bridge.calls
                if call["method"] == "DELETE" and call["path"] == f"/sessions/{session_id}"
            ]
            self.assertEqual(len(delete_calls), 1)
            self.assertIsNone(delete_calls[0]["body"])

            missing, missing_text = self._tool_error(
                "dsh_delete_session", {"session_id": session_id}
            )
            self.assertEqual(missing["error"], "SESSION_NOT_FOUND")
            self.assertIn("HTTP 404", missing["message"])
            self.assertNotIn(self.token, missing_text)

            busy, busy_text = self._tool_error("dsh_delete_session", {"session_id": "busy"})
            self.assertEqual(busy["error"], "SESSION_BUSY")
            self.assertIn("HTTP 409", busy["message"])
            self.assertNotIn(self.token, busy_text)
            self.assertIn("busy", self.bridge.sessions)

            bound_created, _ = self._tool_ok(
                "dsh_create_session",
                {"workspace": "C:/workspace/delete", "title": "Bound delete target", "bind": False},
            )
            bound_session_id = bound_created["session_id"]
            bound, _ = self._tool_ok("dsh_bind_session", {"session_id": bound_session_id})
            self.assertEqual(bound["default_session_id"], bound_session_id)
            bound_error, _ = self._tool_error(
                "dsh_delete_session", {"session_id": bound_session_id}
            )
            self.assertEqual(bound_error["error"], "SESSION_BOUND")
            self.assertIn("HTTP 409", bound_error["message"])
            self.assertIn(bound_session_id, self.bridge.sessions)

            self.bridge._binding = {"default_workspace": None, "default_session_id": None}
            self.bridge.delete_unsupported = True
            unsupported, _ = self._tool_error(
                "dsh_delete_session", {"session_id": bound_session_id}
            )
            self.assertEqual(unsupported["error"], "SESSION_DELETE_UNSUPPORTED")
            self.assertIn("HTTP 501", unsupported["message"])
            self.assertIn(bound_session_id, self.bridge.sessions)
            self.bridge.delete_unsupported = False

            cleaned, _ = self._tool_ok(
                "dsh_delete_session", {"session_id": bound_session_id}
            )
            self.assertEqual(cleaned["session_id"], bound_session_id)
            self.assertNotIn(bound_session_id, self.bridge.sessions)
            bound_session_id = None
        finally:
            self.bridge.delete_unsupported = False
            self.bridge._binding = {"default_workspace": None, "default_session_id": None}
            if session_id in self.bridge.sessions:
                self.bridge.sessions.pop(session_id, None)
            if bound_session_id is not None:
                self.bridge.sessions.pop(bound_session_id, None)

    def test_28_cleanup_preview_uses_safe_defaults_and_reports_candidates(self) -> None:
        now = 1_700_200_000_000
        workspace = "C:/workspace/cleanup-preview"
        other_workspace = "C:/workspace/cleanup-other"
        state = self._remember_cleanup_state()
        self.addCleanup(self._restore_cleanup_state, state)
        self.assertEqual(
            self.bridge.policy,
            {
                "enabled": True,
                "keep_per_workspace": 3,
                "max_age_days": 7,
                "interval_minutes": 60,
            },
        )
        self.bridge.cleanup_now = now
        ids = self._seed_cleanup_sessions("cleanup-preview", workspace, now)
        other_ids = self._seed_stale_other_workspace(
            "cleanup-other-preview", other_workspace, now
        )
        self.bridge._binding = {
            "default_workspace": workspace,
            "default_session_id": ids["bound"],
        }
        sessions_before = set(self.bridge.sessions)

        # No arguments: dry_run=true is the default and nothing is removed.
        default_payload, default_text = self._tool_ok("dsh_cleanup_sessions")
        self.assertIs(default_payload["dry_run"], True)
        self.assertEqual(default_payload["deleted_session_ids"], [])
        self.assertFalse(default_payload["unsupported"])
        self.assertNotIn(self.token, default_text)
        self.assertEqual(self.bridge.cleanup_calls[-1]["dry_run"], True)
        self.assertIsNone(self.bridge.cleanup_calls[-1]["workspace"])
        self.assertEqual(set(self.bridge.sessions), sessions_before)

        payload, text = self._tool_ok(
            "dsh_cleanup_sessions", {"workspace": workspace}
        )
        self.assertNotIn(self.token, text)
        self.assertIs(payload["dry_run"], True)
        self.assertIs(payload["skipped_disabled"], False)
        self.assertEqual(
            payload["policy"],
            {
                "enabled": True,
                "keep_per_workspace": 3,
                "max_age_days": 7,
                "interval_minutes": 60,
            },
        )
        self.assertEqual(
            [candidate["session_id"] for candidate in payload["candidates"]],
            [ids["old_1"], ids["old_2"]],
        )
        self.assertEqual(
            payload["candidates"][0],
            {
                "session_id": ids["old_1"],
                "title": "cleanup-preview old one",
                "workspace": workspace,
                "updated_at": now - 8 * 86_400_000,
            },
        )
        self.assertEqual(
            payload["skipped"],
            [
                {"session_id": ids["bound"], "reason": "bound"},
                {"session_id": ids["running"], "reason": "busy"},
            ],
        )
        self.assertEqual(payload["deleted_session_ids"], [])
        self.assertEqual(payload["errors"], [])
        self.assertEqual(payload["ran_at"], now)
        for session_id in [*ids.values(), *other_ids]:
            self.assertIn(session_id, self.bridge.sessions)
        self.assertNotIn(ids["unmanaged"], self.bridge.managed_session_ids)
        self.assertEqual(self.bridge.cleanup_calls[-1]["workspace"], workspace)
        self.assertEqual(self.bridge.cleanup_calls[-1]["result"], payload)
        cleanup_http_calls = [
            call
            for call in self.bridge.calls
            if call["method"] == "POST" and call["path"] == "/sessions/cleanup"
        ]
        self.assertEqual(
            cleanup_http_calls[-1]["body"],
            {"dry_run": True, "workspace": workspace},
        )

    def test_29_cleanup_actual_deletes_only_eligible_managed_sessions(self) -> None:
        now = 1_700_300_000_000
        workspace = "C:/workspace/cleanup-run"
        other_workspace = "C:/workspace/cleanup-other-run"
        state = self._remember_cleanup_state()
        self.addCleanup(self._restore_cleanup_state, state)
        self.bridge.cleanup_now = now
        ids = self._seed_cleanup_sessions("cleanup-run", workspace, now)
        other_ids = self._seed_stale_other_workspace(
            "cleanup-other-run", other_workspace, now
        )
        self.bridge._binding = {
            "default_workspace": workspace,
            "default_session_id": ids["bound"],
        }

        payload, text = self._tool_ok(
            "dsh_cleanup_sessions",
            {
                "dry_run": False,
                "workspace": workspace,
                "confirmed_session_ids": [ids["old_1"], ids["old_2"]],
            },
        )
        self.assertNotIn(self.token, text)
        self.assertIs(payload["dry_run"], False)
        self.assertEqual(
            payload["candidates"],
            [
                {
                    "session_id": ids["old_1"],
                    "title": "cleanup-run old one",
                    "workspace": workspace,
                    "updated_at": now - 8 * 86_400_000,
                },
                {
                    "session_id": ids["old_2"],
                    "title": ids["old_2"],
                    "workspace": workspace,
                    "updated_at": now - 10 * 86_400_000,
                },
            ],
        )
        self.assertEqual(
            payload["deleted_session_ids"], [ids["old_1"], ids["old_2"]]
        )
        for session_id in (ids["old_1"], ids["old_2"]):
            self.assertNotIn(session_id, self.bridge.sessions)
            self.assertNotIn(session_id, self.bridge.managed_session_ids)
        for key in (
            "keep_1",
            "keep_2",
            "keep_3",
            "recent_overflow",
            "bound",
            "running",
            "unmanaged",
        ):
            self.assertIn(ids[key], self.bridge.sessions, key)
        for session_id in other_ids:
            self.assertIn(session_id, self.bridge.sessions)
        self.assertNotIn(ids["unmanaged"], self.bridge.managed_session_ids)
        self.assertEqual(
            payload["skipped"],
            [
                {"session_id": ids["bound"], "reason": "bound"},
                {"session_id": ids["running"], "reason": "busy"},
            ],
        )
        self.assertEqual(payload["errors"], [])
        self.assertFalse(payload["unsupported"])
        self.assertEqual(self.bridge.cleanup_calls[-1]["result"], payload)
        self.assertEqual(self.bridge.cleanup_calls[-1]["workspace"], workspace)
        self.assertEqual(self.bridge.cleanup_calls[-1]["dry_run"], False)
        cleanup_http_calls = [
            call
            for call in self.bridge.calls
            if call["method"] == "POST" and call["path"] == "/sessions/cleanup"
        ]
        self.assertEqual(
            cleanup_http_calls[-1]["body"],
            {
                "dry_run": False,
                "workspace": workspace,
                "confirmed_session_ids": [ids["old_1"], ids["old_2"]],
            },
        )

    def test_30_cleanup_unsupported_per_session_errors_and_disabled_policy(self) -> None:
        now = 1_700_400_000_000
        workspace = "C:/workspace/cleanup-unsupported"
        state = self._remember_cleanup_state()
        self.addCleanup(self._restore_cleanup_state, state)
        self.bridge.cleanup_now = now
        ids = self._seed_cleanup_sessions("cleanup-unsupported", workspace, now)
        self.bridge._binding = {
            "default_workspace": workspace,
            "default_session_id": ids["bound"],
        }
        # Manual calls run with ignoreEnabled=true even when auto-cleanup is off.
        self.bridge.policy["enabled"] = False
        self.bridge.delete_unsupported = True

        payload, text = self._tool_ok(
            "dsh_cleanup_sessions",
            {
                "dry_run": False,
                "workspace": workspace,
                "confirmed_session_ids": [ids["old_1"], ids["old_2"]],
            },
        )
        self.assertNotIn(self.token, text)
        self.assertIs(payload["dry_run"], False)
        self.assertIs(payload["skipped_disabled"], False)
        self.assertIs(payload["unsupported"], True)
        self.assertEqual(payload["deleted_session_ids"], [])
        self.assertEqual(
            [candidate["session_id"] for candidate in payload["candidates"]],
            [ids["old_1"], ids["old_2"]],
        )
        for key, value in ids.items():
            self.assertIn(value, self.bridge.sessions, key)

        self.bridge.delete_unsupported = False
        self.bridge.cleanup_delete_failures[ids["old_1"]] = "simulated delete failure"
        payload, _ = self._tool_ok(
            "dsh_cleanup_sessions",
            {
                "dry_run": False,
                "workspace": workspace,
                "confirmed_session_ids": [ids["old_1"], ids["old_2"]],
            },
        )
        self.assertEqual(payload["deleted_session_ids"], [ids["old_2"]])
        self.assertEqual(
            payload["errors"],
            [{"session_id": ids["old_1"], "error": "simulated delete failure"}],
        )
        self.assertFalse(payload["unsupported"])
        self.assertIn(ids["old_1"], self.bridge.sessions)
        self.assertIn(ids["old_1"], self.bridge.managed_session_ids)
        self.assertNotIn(ids["old_2"], self.bridge.sessions)

    def test_31_cleanup_old_protocol_exposes_and_calls_prefixed_tool(self) -> None:
        now = 1_700_500_000_000
        workspace = "C:/workspace/cleanup-old-protocol"
        state = self._remember_cleanup_state()
        self.addCleanup(self._restore_cleanup_state, state)
        self.bridge.cleanup_now = now
        ids = self._seed_cleanup_sessions("cleanup-old-protocol", workspace, now)
        self.bridge._binding = {
            "default_workspace": workspace,
            "default_session_id": ids["bound"],
        }

        old = McpSession(self.config_path)
        try:
            init = old.request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "dsh-bridge-tests", "version": "0.4.1"},
                },
            )
            self.assertNotIn("error", init)
            self.assertEqual(init["result"]["protocolVersion"], "2024-11-05")
            old.notify("notifications/initialized", {})
            tools = old.request("tools/list", {})
            names = [tool["name"] for tool in tools["result"]["tools"]]
            self.assertIn("dsh_cleanup_sessions", names)
            # The dsh_ prefix is the tool namespace; no unprefixed alias is exposed.
            self.assertNotIn("cleanup_sessions", names)
            response = old.call_tool("dsh_cleanup_sessions", {"workspace": workspace})
            self.assertNotIn("error", response)
            result = response["result"]
            self.assertFalse(result.get("isError", False))
            self.assertNotIn(self.token, result["content"][0]["text"])
            payload = json.loads(result["content"][0]["text"])
            self.assertIs(payload["dry_run"], True)
            self.assertEqual(payload["deleted_session_ids"], [])
            self.assertEqual(
                [candidate["session_id"] for candidate in payload["candidates"]],
                [ids["old_1"], ids["old_2"]],
            )
            for session_id in ids.values():
                self.assertIn(session_id, self.bridge.sessions)
        finally:
            old.close()

    def test_32_cleanup_confirmation_limits_actual_deletion_to_confirmed_ids(self) -> None:
        now = 1_700_600_000_000
        workspace = "C:/workspace/cleanup-confirmed"
        state = self._remember_cleanup_state()
        self.addCleanup(self._restore_cleanup_state, state)
        self.bridge.cleanup_now = now
        ids = self._seed_cleanup_sessions("cleanup-confirmed", workspace, now)
        self.bridge._binding = {
            "default_workspace": workspace,
            "default_session_id": ids["bound"],
        }

        preview, _ = self._tool_ok("dsh_cleanup_sessions", {"workspace": workspace})
        self.assertEqual(
            [candidate["session_id"] for candidate in preview["candidates"]],
            [ids["old_1"], ids["old_2"]],
        )
        self.assertEqual(self.bridge.cleanup_calls[-1]["dry_run"], True)
        self.assertIsNone(self.bridge.cleanup_calls[-1]["confirmed_session_ids"])

        # Deleting only the first previewed candidate must never touch the second
        # candidate, even though it is still eligible. Unknown confirmed ids are ignored.
        payload, text = self._tool_ok(
            "dsh_cleanup_sessions",
            {
                "dry_run": False,
                "workspace": workspace,
                "confirmed_session_ids": [ids["old_1"], "not-a-managed-session"],
            },
        )
        self.assertNotIn(self.token, text)
        self.assertEqual(
            [candidate["session_id"] for candidate in payload["candidates"]],
            [ids["old_1"], ids["old_2"]],
        )
        self.assertEqual(payload["deleted_session_ids"], [ids["old_1"]])
        self.assertNotIn(ids["old_1"], self.bridge.sessions)
        self.assertIn(ids["old_2"], self.bridge.sessions)
        self.assertIn(ids["old_2"], self.bridge.managed_session_ids)
        self.assertNotIn(ids["old_1"], self.bridge.managed_session_ids)
        for key in ("keep_1", "keep_2", "keep_3", "recent_overflow", "bound", "running", "unmanaged"):
            self.assertIn(ids[key], self.bridge.sessions, key)
        self.assertEqual(
            self.bridge.cleanup_calls[-1]["confirmed_session_ids"],
            [ids["old_1"], "not-a-managed-session"],
        )
        cleanup_http_calls = [
            call
            for call in self.bridge.calls
            if call["method"] == "POST" and call["path"] == "/sessions/cleanup"
        ]
        self.assertEqual(
            cleanup_http_calls[-1]["body"],
            {
                "dry_run": False,
                "workspace": workspace,
                "confirmed_session_ids": [ids["old_1"], "not-a-managed-session"],
            },
        )

        # An empty confirmation list is a valid explicit choice and deletes nothing.
        empty_payload, _ = self._tool_ok(
            "dsh_cleanup_sessions",
            {"dry_run": False, "workspace": workspace, "confirmed_session_ids": []},
        )
        self.assertEqual(empty_payload["deleted_session_ids"], [])
        self.assertEqual(
            [candidate["session_id"] for candidate in empty_payload["candidates"]],
            [ids["old_2"]],
        )
        self.assertIn(ids["old_2"], self.bridge.sessions)

    def test_33_cleanup_manual_dry_run_false_requires_confirmed_session_ids(self) -> None:
        now = 1_700_700_000_000
        workspace = "C:/workspace/cleanup-requires-confirmation"
        state = self._remember_cleanup_state()
        self.addCleanup(self._restore_cleanup_state, state)
        self.bridge.cleanup_now = now
        ids = self._seed_cleanup_sessions("cleanup-requires-confirmation", workspace, now)
        cleanup_calls_before = len(self.bridge.cleanup_calls)
        http_calls_before = len(self.bridge.calls)

        payload, text = self._tool_error(
            "dsh_cleanup_sessions", {"dry_run": False, "workspace": workspace}
        )
        self.assertNotIn(self.token, text)
        self.assertEqual(payload["error"], "INVALID_REQUEST")
        self.assertIn("confirmed_session_ids", payload["message"])
        self.assertEqual(len(self.bridge.cleanup_calls), cleanup_calls_before)
        self.assertEqual(len(self.bridge.calls), http_calls_before)
        for session_id in ids.values():
            self.assertIn(session_id, self.bridge.sessions)


class McpCodexE2ETests(unittest.TestCase):
    """Real stdio MCP subprocess over an isolated Codex home and fake CLI."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="codex-mcp-e2e-")
        cls.root = Path(cls._tmp.name)
        cls.home = cls.root / "codex-home"
        cls.home.mkdir()
        cls.workspace = cls.root / "Project Alpha"
        cls.workspace.mkdir()
        cls.log_path = cls.root / "fake-codex.jsonl"
        cls.fake_script = cls.root / "fake_codex.py"
        cls.fake_script.write_text(
            "#!" + sys.executable + "\n" + FAKE_CODEX,
            encoding="utf-8",
        )
        if os.name == "nt":
            cls.fake_bin = cls.root / "fake_codex.cmd"
            cls.fake_bin.write_text(
                '@echo off\r\n"' + sys.executable + '" "' + str(cls.fake_script) + '" %*\r\n',
                encoding="utf-8",
            )
        else:
            cls.fake_bin = cls.fake_script
            cls.fake_script.chmod(0o755)
        (cls.home / "config.toml").write_text(DEFAULT_CONFIG, encoding="utf-8")
        (cls.home / "cc-switch-model-catalog.json").write_text(
            json.dumps(DEFAULT_CATALOG, ensure_ascii=False),
            encoding="utf-8",
        )
        cls.codex_env = {
            "DSH_BRIDGE_CODEX_HOME": str(cls.home),
            "DSH_BRIDGE_CODEX_BIN": str(cls.fake_bin),
            "FAKE_CODEX_LOG": str(cls.log_path),
            "FAKE_CODEX_THREAD_ID": REAL_THREAD,
            "PYTHONIOENCODING": "utf-8",
        }
        cls.mcp = McpSession(None, extra_env=cls.codex_env)
        init = cls.mcp.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "dsh-bridge-codex-tests", "version": "0.4.1"},
            },
        )
        if "error" in init or init.get("result", {}).get("protocolVersion") != "2025-06-18":
            raise AssertionError(f"initialize failed: {init}")
        cls.mcp.notify("notifications/initialized", {})

    @classmethod
    def tearDownClass(cls) -> None:
        cls.mcp.close()
        cls._tmp.cleanup()

    def _tool_ok(self, name: str, arguments: dict[str, Any] | None = None) -> tuple[dict[str, Any], str]:
        response = self.mcp.call_tool(name, arguments)
        self.assertNotIn("error", response, f"Unexpected JSON-RPC error: {response}")
        result = response["result"]
        self.assertFalse(result.get("isError", False), f"Unexpected tool error: {result}")
        text = result["content"][0]["text"]
        self.assertIsInstance(text, str)
        return json.loads(text), text

    def _tool_error(self, name: str, arguments: dict[str, Any] | None = None) -> tuple[dict[str, Any], str]:
        response = self.mcp.call_tool(name, arguments)
        self.assertNotIn("error", response, f"Expected a tool result, got JSON-RPC error: {response}")
        result = response["result"]
        self.assertTrue(result.get("isError"), f"Expected isError=true, got: {result}")
        text = result["content"][0]["text"]
        self.assertIsInstance(text, str)
        return json.loads(text), text

    def _codex_log(self) -> list[dict[str, Any]]:
        if not self.log_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_01_health_models_and_empty_listings(self) -> None:
        health, health_text = self._tool_ok("codex_health")
        self.assertIs(health["ok"], True)
        self.assertEqual(health["version"], "codex-cli 0.123.4")
        self.assertEqual(health["codex_home"], str(self.home))
        self.assertIs(health["db_readable"], False)
        self.assertNotIn("catalog-secret-key", health_text)

        models, models_text = self._tool_ok("codex_list_models")
        self.assertIs(models["ok"], True)
        self.assertEqual([model["id"] for model in models["models"]], [SLASH_MODEL, ALT_MODEL])
        first = models["models"][0]
        self.assertEqual(first["provider"], "ccs")
        self.assertEqual(
            [effort["id"] for effort in first["reasoning_efforts"]],
            ["low", "medium", "high"],
        )
        self.assertIs(first["is_default"], True)
        self.assertNotIn("catalog-secret-key", models_text)
        self.assertNotIn("config-secret-key", models_text)

        workspaces, _ = self._tool_ok("codex_list_workspaces")
        self.assertEqual(workspaces, {"ok": True, "workspaces": []})
        sessions, _ = self._tool_ok("codex_list_sessions")
        self.assertEqual(sessions, {"ok": True, "sessions": []})

    def test_02_create_send_wait_and_delete_roundtrip(self) -> None:
        created, created_text = self._tool_ok(
            "codex_create_session",
            {
                "workspace": str(self.workspace),
                "title": "Codex E2E review",
                "model": SLASH_MODEL,
                "provider": "ccs",
                "reasoning_effort": "high",
                "bind": False,
            },
        )
        self.assertEqual(created["sandbox_mode"], "read-only")
        self.assertIs(created["bound"], False)
        self.assertEqual(created["model"], SLASH_MODEL)
        self.assertEqual(created["model_provider"], "ccs")
        self.assertEqual(created["reasoning_effort"], "high")
        session_id = created["session_id"]
        self.assertTrue(session_id.startswith("codex-pending-"))
        self.assertNotIn("api_key", created_text)

        listed, _ = self._tool_ok("codex_list_sessions", {"workspace": str(self.workspace)})
        row = next(item for item in listed["sessions"] if item["id"] == session_id)
        self.assertEqual(row["sandbox_mode"], "read-only")
        self.assertEqual(row["status"], "idle")

        sent, _ = self._tool_ok(
            "codex_send_task",
            {"session_id": session_id, "prompt": "review this diff"},
        )
        self.assertIs(sent["ok"], True)
        self.assertEqual(sent["status"], "running")
        self.assertIsInstance(sent["turn_id"], str)

        waited, _ = self._tool_ok(
            "codex_wait_session",
            {"session_id": sent["session_id"], "timeout_sec": 15},
        )
        self.assertIs(waited["completed"], True)
        self.assertEqual(waited["status"], "idle")
        self.assertEqual(waited["last_assistant_message"], "Final answer from fake.")

        exec_entries = [entry for entry in self._codex_log() if entry["kind"] == "exec"]
        self.assertEqual(len(exec_entries), 1)
        self.assertIn("read-only", exec_entries[0]["argv"])
        self.assertEqual(exec_entries[0]["stdin"], "review this diff")

        deleted, _ = self._tool_ok("codex_delete_session", {"session_id": waited["session_id"]})
        self.assertEqual(deleted["session_id"], waited["session_id"])
        after, _ = self._tool_ok("codex_list_sessions")
        self.assertNotIn(waited["session_id"], [item["id"] for item in after["sessions"]])

        # SESSION_BOUND protects the default binding until the binding moves on.
        bound_created, _ = self._tool_ok(
            "codex_create_session",
            {"workspace": str(self.workspace), "title": "Bound review"},
        )
        self.assertIs(bound_created["bound"], True)
        bound_id = bound_created["session_id"]
        bound_error, bound_text = self._tool_error("codex_delete_session", {"session_id": bound_id})
        self.assertEqual(bound_error["error"], "SESSION_BOUND")
        self.assertIn("default binding", bound_error["message"])
        self.assertNotIn("catalog-secret-key", bound_text)

        new_bound, _ = self._tool_ok(
            "codex_create_session",
            {"workspace": str(self.workspace), "title": "New bound review"},
        )
        self.assertEqual(new_bound["default_session_id"], new_bound["session_id"])
        cleaned, _ = self._tool_ok("codex_delete_session", {"session_id": bound_id})
        self.assertEqual(cleaned["session_id"], bound_id)
        binding, _ = self._tool_ok("codex_get_binding")
        self.assertEqual(binding["default_session_id"], new_bound["session_id"])

    def test_03_bind_set_model_default_title_and_errors(self) -> None:
        created, _ = self._tool_ok(
            "codex_create_session",
            {"workspace": str(self.workspace), "bind": False},
        )
        self.assertEqual(created["title"], "Codex Project Alpha")
        self.assertEqual(created["sandbox_mode"], "read-only")
        session_id = created["session_id"]

        bound, _ = self._tool_ok("codex_bind_session", {"session_id": session_id})
        self.assertEqual(bound["default_session_id"], session_id)
        binding, _ = self._tool_ok("codex_get_binding")
        self.assertEqual(binding["default_session_id"], session_id)

        switched, _ = self._tool_ok(
            "codex_set_session_model",
            {"model": ALT_MODEL, "reasoning_effort": "high"},
        )
        self.assertEqual(switched["session_id"], session_id)
        self.assertEqual(switched["model"], ALT_MODEL)
        self.assertEqual(switched["model_provider"], "openai")
        self.assertEqual(switched["reasoning_effort"], "high")
        listed, _ = self._tool_ok("codex_list_sessions", {"workspace": str(self.workspace)})
        row = next(item for item in listed["sessions"] if item["id"] == session_id)
        self.assertEqual(row["model"], ALT_MODEL)
        self.assertEqual(row["reasoning_effort"], "high")

        missing_session, _ = self._tool_error(
            "codex_send_task", {"session_id": "missing-session", "prompt": "x"}
        )
        self.assertEqual(missing_session["error"], "SESSION_NOT_FOUND")
        missing_workspace, _ = self._tool_error(
            "codex_create_session",
            {"workspace": str(self.root / "no-such-dir"), "title": "nope"},
        )
        self.assertEqual(missing_workspace["error"], "WORKSPACE_NOT_FOUND")
        missing_model, _ = self._tool_error(
            "codex_set_session_model", {"session_id": session_id, "model": "not-a-model"}
        )
        self.assertEqual(missing_model["error"], "MODEL_NOT_FOUND")
        missing_delete, _ = self._tool_error(
            "codex_delete_session", {"session_id": "missing-session"}
        )
        self.assertEqual(missing_delete["error"], "SESSION_NOT_FOUND")

        for name, arguments in (
            ("codex_create_session", {}),
            ("codex_create_session", {"workspace": str(self.workspace), "provider": "ccs"}),
            ("codex_create_session", {"workspace": str(self.workspace), "sandbox_mode": "bogus"}),
            ("codex_wait_session", {"timeout_sec": 121}),
            ("codex_delete_session", {}),
        ):
            with self.subTest(name=name, arguments=arguments):
                response = self.mcp.call_tool(name, arguments)
                self.assertEqual(response.get("error", {}).get("code"), -32602, response)

    def test_04_wait_cli_codex_backend_uses_default_binding(self) -> None:
        created, _ = self._tool_ok(
            "codex_create_session",
            {"workspace": str(self.workspace), "title": "wait_cli codex"},
        )
        bound, _ = self._tool_ok("codex_bind_session", {"session_id": created["session_id"]})
        self.assertEqual(bound["default_session_id"], created["session_id"])
        sent, _ = self._tool_ok(
            "codex_send_task",
            {"session_id": created["session_id"], "prompt": "cli wait test"},
        )
        self.assertEqual(sent["status"], "running")

        env = os.environ.copy()
        env.update(self.codex_env)
        completed = subprocess.run(
            [
                sys.executable,
                str(SERVER_PATH.parent / "wait_cli.py"),
                "--backend",
                "codex",
                "--timeout",
                "30",
            ],
            text=True,
            encoding="utf-8",
            capture_output=True,
            env=env,
            timeout=40,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertIs(payload["completed"], True)
        self.assertEqual(payload["status"], "idle")
        self.assertEqual(payload["last_assistant_message"], "Final answer from fake.")
        self.assertEqual(payload["session_id"], REAL_THREAD)


if __name__ == "__main__":
    unittest.main()
