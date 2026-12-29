"""End-to-end tests: MCP stdio server subprocess <-> mock bridge over HTTP."""

from __future__ import annotations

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

from mock_bridge import MockBridge  # noqa: E402

SERVER_PATH = TESTS_DIR.parent / "server" / "mcp_server.py"


class McpSession:
    """Interactive JSON-RPC client around the stdio server subprocess."""

    def __init__(self, config_path: Path | str | None) -> None:
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        if config_path is None:
            env.pop("DSH_BRIDGE_CONFIG", None)
        else:
            env["DSH_BRIDGE_CONFIG"] = str(config_path)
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
                "clientInfo": {"name": "dsh-bridge-tests", "version": "0.1.0"},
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

    def test_01_initialize_notifications_and_ping(self) -> None:
        response = self.mcp.request(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "dsh-bridge-tests", "version": "0.1.0"},
            },
        )
        self.assertNotIn("error", response)
        result = response["result"]
        self.assertEqual(result["protocolVersion"], "2025-03-26")
        self.assertEqual(result["serverInfo"], {"name": "dsh-bridge", "version": "0.1.0"})
        self.assertFalse(result["capabilities"]["tools"]["listChanged"])
        self.assertIn("dsh_list_sessions", result["instructions"])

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
            ["dsh_health", "dsh_list_sessions", "dsh_send_task", "dsh_wait_session"],
        )
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertFalse(tool["inputSchema"]["additionalProperties"])
            self.assertIsInstance(tool["description"], str)
            self.assertTrue(tool["description"])

        send_schema = next(tool for tool in tools if tool["name"] == "dsh_send_task")["inputSchema"]
        self.assertEqual(set(send_schema["required"]), {"session_id", "prompt"})
        self.assertTrue(send_schema["properties"]["wait"]["default"])
        self.assertEqual(send_schema["properties"]["timeout_sec"]["default"], 3600.0)
        self.assertEqual(send_schema["properties"]["timeout_sec"]["minimum"], 0.1)
        self.assertEqual(send_schema["properties"]["timeout_sec"]["maximum"], 86400.0)
        wait_schema = next(tool for tool in tools if tool["name"] == "dsh_wait_session")["inputSchema"]
        self.assertEqual(wait_schema["required"], ["session_id"])
        self.assertNotIn(self.token, json.dumps(tools, ensure_ascii=False))

    def test_03_health(self) -> None:
        payload, text = self._tool_ok("dsh_health")
        self.assertEqual(payload, {"ok": True, "version": "0.1.0", "pid": 1234, "uptime_sec": 42})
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
            self.assertEqual(set(session), {"id", "title", "workspace", "status", "updated_at"})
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
            ["dsh_health", "dsh_list_sessions", "dsh_send_task", "dsh_wait_session"],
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


if __name__ == "__main__":
    unittest.main()
