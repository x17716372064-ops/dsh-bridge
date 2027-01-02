"""Unit tests for the pure-Python MCP server helpers."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parent.parent / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import mcp_server  # noqa: E402


class BridgeConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "commander-bridge.json"
        self.token = "s" * 64

    def _write(self, payload: object) -> None:
        self.path.write_text(json.dumps(payload), encoding="utf-8")

    def _load(self) -> mcp_server.BridgeConfig:
        return mcp_server.load_bridge_config({"DSH_BRIDGE_CONFIG": str(self.path)})

    def test_loads_loopback_config_and_normalizes_host(self) -> None:
        self._write({"host": "localhost", "port": 17890, "token": self.token})
        config = self._load()
        self.assertEqual(config.host, "127.0.0.1")
        self.assertEqual(config.port, 17890)
        self.assertEqual(config.token, self.token)
        self.assertEqual(config.path, self.path)

    def test_missing_config_raises_without_token(self) -> None:
        with self.assertRaises(mcp_server.BridgeConfigError) as caught:
            self._load()
        self.assertIn(str(self.path), str(caught.exception))
        self.assertIn("not found", str(caught.exception))

    def test_invalid_json_raises_without_echoing_contents(self) -> None:
        self.path.write_text('{"token": "' + self.token + '",', encoding="utf-8")
        with self.assertRaises(mcp_server.BridgeConfigError) as caught:
            self._load()
        self.assertIn("not valid JSON", str(caught.exception))
        self.assertNotIn(self.token, str(caught.exception))

    def test_non_object_config_is_rejected(self) -> None:
        self._write(["not", "an", "object"])
        with self.assertRaisesRegex(mcp_server.BridgeConfigError, "JSON object"):
            self._load()

    def test_non_loopback_host_is_rejected(self) -> None:
        for host in ("0.0.0.0", "192.168.1.10", "example.com", "", None, 123):
            with self.subTest(host=host):
                self._write({"host": host, "port": 17890, "token": self.token})
                with self.assertRaises(mcp_server.BridgeConfigError) as caught:
                    self._load()
                self.assertIn("loopback", str(caught.exception))
                self.assertNotIn(self.token, str(caught.exception))

    def test_invalid_ports_are_rejected(self) -> None:
        for port in (0, -1, 65536, "17890", 17890.0, True, None):
            with self.subTest(port=port):
                self._write({"host": "127.0.0.1", "port": port, "token": self.token})
                with self.assertRaisesRegex(mcp_server.BridgeConfigError, "integer port"):
                    self._load()

    def test_invalid_tokens_are_rejected(self) -> None:
        for token in ("", None, 123, ["x"]):
            with self.subTest(token=token):
                self._write({"host": "127.0.0.1", "port": 17890, "token": token})
                with self.assertRaisesRegex(mcp_server.BridgeConfigError, "non-empty token"):
                    self._load()


class HelperTests(unittest.TestCase):
    def test_redact_replaces_every_occurrence(self) -> None:
        self.assertEqual(mcp_server.redact("a secret b secret", "secret"), "a [REDACTED] b [REDACTED]")
        self.assertEqual(mcp_server.redact("unchanged", None), "unchanged")
        self.assertEqual(mcp_server.redact("unchanged", ""), "unchanged")

    def test_format_timeout_integer_and_fractional(self) -> None:
        self.assertEqual(mcp_server._format_timeout(3600.0), "3600")
        self.assertEqual(mcp_server._format_timeout(0.5), "0.5")
        self.assertEqual(mcp_server._format_timeout(0.1), "0.1")
        self.assertEqual(mcp_server._format_timeout(1.25), "1.25")

    def test_initialize_echoes_supported_version_and_falls_back(self) -> None:
        result = mcp_server._initialize({"protocolVersion": "2025-06-18"})
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(result["serverInfo"], {"name": "dsh-bridge", "version": "0.4.1"})
        self.assertFalse(result["capabilities"]["tools"]["listChanged"])
        self.assertIn("two automatic repair rounds", result["instructions"])
        self.assertIn("dsh_list_workspaces", result["instructions"])
        self.assertIn("dsh_list_models", result["instructions"])
        self.assertIn("codex_list_models", result["instructions"])
        self.assertIn("--backend codex", result["instructions"])
        self.assertIn("wait_cli.py", result["instructions"])
        self.assertIn("dsh_cleanup_sessions", result["instructions"])
        self.assertIn("confirmed_session_ids", result["instructions"])

        fallback = mcp_server._initialize({"protocolVersion": "1999-01-01"})
        self.assertEqual(fallback["protocolVersion"], mcp_server.DEFAULT_PROTOCOL_VERSION)
        self.assertEqual(mcp_server._initialize(None)["protocolVersion"], mcp_server.DEFAULT_PROTOCOL_VERSION)
        with self.assertRaises(mcp_server.RpcError):
            mcp_server._initialize("not-an-object")

    def test_tool_catalog_is_minimal_and_closed(self) -> None:
        self.assertEqual(
            [tool["name"] for tool in mcp_server.TOOLS],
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
        for tool in mcp_server.TOOLS:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertFalse(tool["inputSchema"]["additionalProperties"])

        send_schema = next(tool for tool in mcp_server.TOOLS if tool["name"] == "dsh_send_task")["inputSchema"]
        self.assertEqual(set(send_schema["required"]), {"prompt"})
        self.assertEqual(send_schema["properties"]["wait"], {
            "type": "boolean",
            "default": False,
            "description": send_schema["properties"]["wait"]["description"],
        })
        self.assertEqual(send_schema["properties"]["timeout_sec"]["minimum"], 0.1)
        self.assertEqual(send_schema["properties"]["timeout_sec"]["default"], 120.0)
        self.assertEqual(send_schema["properties"]["timeout_sec"]["maximum"], 120.0)

        wait_schema = next(tool for tool in mcp_server.TOOLS if tool["name"] == "dsh_wait_session")["inputSchema"]
        self.assertNotIn("required", wait_schema)
        self.assertEqual(wait_schema["properties"]["timeout_sec"]["default"], 120.0)
        self.assertEqual(wait_schema["properties"]["timeout_sec"]["maximum"], 120.0)

        create_schema = next(tool for tool in mcp_server.TOOLS if tool["name"] == "dsh_create_session")["inputSchema"]
        self.assertEqual(create_schema["required"], ["workspace"])
        self.assertTrue(create_schema["properties"]["bind"]["default"])
        self.assertIn("title", create_schema["properties"])
        self.assertIn("model", create_schema["properties"])
        self.assertIn("provider", create_schema["properties"])
        self.assertIn("reasoning_effort", create_schema["properties"])
        set_model_schema = next(
            tool for tool in mcp_server.TOOLS if tool["name"] == "dsh_set_session_model"
        )["inputSchema"]
        self.assertEqual(set_model_schema["required"], ["model"])
        self.assertEqual(
            set(set_model_schema["properties"]),
            {"session_id", "model", "provider", "reasoning_effort"},
        )
        delete_schema = next(
            tool for tool in mcp_server.TOOLS if tool["name"] == "dsh_delete_session"
        )["inputSchema"]
        self.assertEqual(delete_schema["required"], ["session_id"])
        self.assertEqual(set(delete_schema["properties"]), {"session_id"})
        cleanup_schema = next(
            tool for tool in mcp_server.TOOLS if tool["name"] == "dsh_cleanup_sessions"
        )["inputSchema"]
        self.assertEqual(
            set(cleanup_schema["properties"]),
            {"dry_run", "workspace", "confirmed_session_ids"},
        )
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
        self.assertIs(cleanup_schema["properties"]["dry_run"]["default"], True)
        self.assertEqual(cleanup_schema["properties"]["workspace"]["type"], "string")
        self.assertEqual(
            cleanup_schema["properties"]["confirmed_session_ids"]["items"]["type"], "string"
        )
        self.assertEqual(
            next(tool for tool in mcp_server.TOOLS if tool["name"] == "dsh_list_models")["inputSchema"],
            {"type": "object", "properties": {}, "additionalProperties": False},
        )
        list_sessions = next(tool for tool in mcp_server.TOOLS if tool["name"] == "dsh_list_sessions")["inputSchema"]
        self.assertIn("workspace", list_sessions["properties"])
        bind_schema = next(tool for tool in mcp_server.TOOLS if tool["name"] == "dsh_bind_session")["inputSchema"]
        self.assertEqual(bind_schema["required"], ["session_id"])
        self.assertIn("workspace", bind_schema["properties"])

    def test_codex_tool_schemas_mirror_dsh_contracts(self) -> None:
        tools = {tool["name"]: tool for tool in mcp_server.TOOLS}
        for name in (
            "codex_health",
            "codex_list_models",
            "codex_get_binding",
            "codex_list_workspaces",
        ):
            self.assertEqual(
                tools[name]["inputSchema"],
                {"type": "object", "properties": {}, "additionalProperties": False},
            )
        create_schema = tools["codex_create_session"]["inputSchema"]
        self.assertEqual(create_schema["required"], ["workspace"])
        self.assertTrue(create_schema["properties"]["bind"]["default"])
        self.assertEqual(create_schema["properties"]["sandbox_mode"]["default"], "read-only")
        self.assertEqual(
            create_schema["properties"]["sandbox_mode"]["enum"],
            ["read-only", "workspace-write", "danger-full-access"],
        )
        self.assertEqual(
            set(create_schema["properties"]),
            {"workspace", "title", "model", "provider", "reasoning_effort", "sandbox_mode", "bind"},
        )
        for name in ("codex_send_task", "dsh_send_task"):
            schema = tools[name]["inputSchema"]
            self.assertEqual(set(schema["required"]), {"prompt"})
            self.assertFalse(schema["properties"]["wait"]["default"])
            self.assertEqual(schema["properties"]["timeout_sec"]["default"], 120.0)
            self.assertEqual(schema["properties"]["timeout_sec"]["minimum"], 0.1)
            self.assertEqual(schema["properties"]["timeout_sec"]["maximum"], 120.0)
        for name in ("codex_wait_session", "dsh_wait_session"):
            schema = tools[name]["inputSchema"]
            self.assertNotIn("required", schema)
            self.assertEqual(schema["properties"]["timeout_sec"]["default"], 120.0)
            self.assertEqual(schema["properties"]["timeout_sec"]["maximum"], 120.0)
        self.assertEqual(
            tools["codex_set_session_model"]["inputSchema"]["required"],
            ["model"],
        )
        self.assertEqual(
            set(tools["codex_set_session_model"]["inputSchema"]["properties"]),
            {"session_id", "model", "provider", "reasoning_effort"},
        )
        self.assertEqual(tools["codex_delete_session"]["inputSchema"]["required"], ["session_id"])
        self.assertEqual(set(tools["codex_list_sessions"]["inputSchema"]["properties"]), {"workspace", "include_archived"})
        self.assertEqual(tools["codex_bind_session"]["inputSchema"]["required"], ["session_id"])
        self.assertIn("workspace", tools["codex_bind_session"]["inputSchema"]["properties"])

    def test_tool_wait_timeout_is_hard_capped_at_120_seconds(self) -> None:
        self.assertEqual(
            mcp_server._timeout_value({}, "timeout_sec", mcp_server.DEFAULT_TOOL_WAIT_TIMEOUT_SEC),
            120.0,
        )
        self.assertEqual(mcp_server.MAX_TOOL_WAIT_TIMEOUT_SEC, 120.0)
        for value in (120.1, 3600, 86400):
            with self.subTest(value=value):
                with self.assertRaises(mcp_server.RpcError):
                    mcp_server._timeout_value({"timeout_sec": value}, "timeout_sec", 120.0)
        with self.assertRaises(mcp_server.RpcError):
            mcp_server.call_tool("dsh_wait_session", {"timeout_sec": 121})
        with self.assertRaises(mcp_server.RpcError):
            mcp_server.call_tool("codex_wait_session", {"timeout_sec": 121})

    def test_optional_workspace_and_session_validation(self) -> None:
        self.assertIsNone(mcp_server._optional_nonempty_string({}, "workspace"))
        self.assertIsNone(mcp_server._optional_nonempty_string({"workspace": None}, "workspace"))
        self.assertEqual(mcp_server._optional_nonempty_string({"workspace": "C:/work"}, "workspace"), "C:/work")
        for value in ("", "   ", 42, []):
            with self.subTest(value=value):
                with self.assertRaises(mcp_server.RpcError):
                    mcp_server._optional_nonempty_string({"workspace": value}, "workspace")

    def test_model_selection_fields_require_model_for_reasoning_effort(self) -> None:
        self.assertEqual(
            mcp_server._model_selection_fields({"model": "m"}, required=False),
            ("m", None, None),
        )
        self.assertEqual(
            mcp_server._model_selection_fields(
                {"model": "m", "provider": "alt", "reasoning_effort": "high"},
                required=False,
            ),
            ("m", "alt", "high"),
        )
        with self.assertRaises(mcp_server.RpcError):
            mcp_server._model_selection_fields({"reasoning_effort": "high"}, required=False)
        with self.assertRaises(mcp_server.RpcError):
            mcp_server._model_selection_fields({"provider": "alt"}, required=False)
        with self.assertRaises(mcp_server.RpcError):
            mcp_server._model_selection_fields({}, required=True)

    def test_only_tools_call_requests_are_dispatched_to_workers(self) -> None:
        tool_call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {}}
        ping = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
        notification = {"jsonrpc": "2.0", "method": "tools/call"}
        self.assertTrue(mcp_server._is_async_message(tool_call))
        self.assertTrue(mcp_server._is_async_message([ping, tool_call]))
        self.assertFalse(mcp_server._is_async_message(ping))
        self.assertFalse(mcp_server._is_async_message(notification))
        self.assertFalse(mcp_server._is_async_message([ping, notification]))
        self.assertFalse(mcp_server._is_async_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}))

    def test_unknown_tool_and_bad_arguments_are_rpc_errors(self) -> None:
        with self.assertRaises(mcp_server.RpcError) as unknown:
            mcp_server.call_tool("no_such_tool", {})
        self.assertEqual(unknown.exception.code, -32602)
        with self.assertRaises(mcp_server.RpcError) as extra:
            mcp_server.call_tool("dsh_health", {"unexpected": True})
        self.assertEqual(extra.exception.code, -32602)
        with self.assertRaises(mcp_server.RpcError) as codex_extra:
            mcp_server.call_tool("codex_health", {"unexpected": True})
        self.assertEqual(codex_extra.exception.code, -32602)
        with self.assertRaises(mcp_server.RpcError) as codex_provider:
            mcp_server.call_tool("codex_create_session", {"workspace": "C:/work", "provider": "alt"})
        self.assertEqual(codex_provider.exception.code, -32602)
        with self.assertRaises(mcp_server.RpcError) as codex_effort:
            mcp_server.call_tool("codex_set_session_model", {"reasoning_effort": "high"})
        self.assertEqual(codex_effort.exception.code, -32602)
        with self.assertRaises(mcp_server.RpcError) as codex_sandbox:
            mcp_server.call_tool(
                "codex_create_session",
                {"workspace": "C:/work", "sandbox_mode": "danger-unknown"},
            )
        self.assertEqual(codex_sandbox.exception.code, -32602)
        with self.assertRaises(mcp_server.RpcError) as codex_wait:
            mcp_server.call_tool("codex_send_task", {"prompt": "x", "wait": "yes"})
        self.assertEqual(codex_wait.exception.code, -32602)

    def test_codex_bridge_errors_are_sanitized_tool_errors(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            missing_bin = Path(directory) / "missing-codex"
            with mock.patch.dict(
                os.environ,
                {
                    "DSH_BRIDGE_CODEX_HOME": directory,
                    "DSH_BRIDGE_CODEX_BIN": str(missing_bin),
                },
            ):
                result = mcp_server.call_tool("codex_health", {})
        self.assertTrue(result.get("isError"))
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload["ok"], False)
        self.assertEqual(payload["error"], "CODEX_NOT_FOUND")
        self.assertIn("missing", payload["message"].lower())

    def test_tools_call_rejects_bad_envelope(self) -> None:
        for params in (None, [], {"arguments": {}}, {"name": ""}, {"name": 5}):
            with self.subTest(params=params):
                with self.assertRaises(mcp_server.RpcError) as caught:
                    mcp_server._tools_call(params)
                self.assertEqual(caught.exception.code, -32602)

    def test_handle_message_notifications_have_no_response(self) -> None:
        self.assertIsNone(mcp_server._handle_message({
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
        }))
        error = mcp_server._handle_message({"jsonrpc": "2.0", "id": 7, "method": "missing/method"})
        self.assertEqual(error["error"]["code"], -32601)
        invalid = mcp_server._handle_message({"jsonrpc": "1.0", "id": 8, "method": "ping"})
        self.assertEqual(invalid["error"]["code"], -32600)


class CleanupToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.token = "t" * 64
        self.config = mcp_server.BridgeConfig(
            host="127.0.0.1",
            port=17890,
            token=self.token,
            path=Path("commander-bridge.json"),
        )
        config_patch = mock.patch.object(
            mcp_server, "load_bridge_config", return_value=self.config
        )
        config_patch.start()
        self.addCleanup(config_patch.stop)
        client_patch = mock.patch.object(mcp_server, "BridgeClient")
        self.client_class = client_patch.start()
        self.addCleanup(client_patch.stop)
        self.client = self.client_class.return_value
        self.expected = {
            "ok": True,
            "dry_run": True,
            "skipped_disabled": False,
            "policy": {
                "enabled": True,
                "keep_per_workspace": 3,
                "max_age_days": 7,
                "interval_minutes": 60,
            },
            "candidates": [],
            "deleted_session_ids": [],
            "skipped": [],
            "errors": [],
            "unsupported": False,
            "ran_at": 1_700_000_000_000,
        }
        self.client.cleanup_sessions.return_value = self.expected

    def _payload(self, result: dict) -> dict:
        return json.loads(result["content"][0]["text"])

    def test_defaults_to_preview_and_passes_arguments(self) -> None:
        result = mcp_server.call_tool("dsh_cleanup_sessions", {})
        self.assertFalse(result.get("isError", False))
        self.assertEqual(self._payload(result), self.expected)
        self.client.cleanup_sessions.assert_called_once_with(True, None, None)

        self.client.cleanup_sessions.reset_mock()
        result = mcp_server.call_tool(
            "dsh_cleanup_sessions",
            {
                "dry_run": False,
                "workspace": "C:/work/cleanup",
                "confirmed_session_ids": ["a"],
            },
        )
        self.assertFalse(result.get("isError", False))
        self.client.cleanup_sessions.assert_called_once_with(False, "C:/work/cleanup", ["a"])

        # Confirmed ids are passed through, deduplicated, and only used with an explicit request.
        self.client.cleanup_sessions.reset_mock()
        mcp_server.call_tool(
            "dsh_cleanup_sessions",
            {"dry_run": False, "confirmed_session_ids": ["a", "a", "b"]},
        )
        self.client.cleanup_sessions.assert_called_once_with(False, None, ["a", "b"])

        # An empty confirmation list is valid and asks for zero deletions.
        self.client.cleanup_sessions.reset_mock()
        result = mcp_server.call_tool(
            "dsh_cleanup_sessions", {"dry_run": False, "confirmed_session_ids": []}
        )
        self.assertFalse(result.get("isError", False))
        self.client.cleanup_sessions.assert_called_once_with(False, None, [])

        # An explicit null workspace is treated as omitted, matching list_sessions.
        self.client.cleanup_sessions.reset_mock()
        mcp_server.call_tool("dsh_cleanup_sessions", {"workspace": None})
        self.client.cleanup_sessions.assert_called_once_with(True, None, None)

    def test_dry_run_false_requires_confirmed_session_ids(self) -> None:
        for arguments in (
            {"dry_run": False},
            {"dry_run": False, "workspace": "C:/work/cleanup"},
        ):
            with self.subTest(arguments=arguments):
                result = mcp_server.call_tool("dsh_cleanup_sessions", arguments)
                self.assertTrue(result.get("isError"))
                payload = self._payload(result)
                self.assertEqual(payload["error"], "INVALID_REQUEST")
                self.assertIn("confirmed_session_ids", payload["message"])
                self.client.cleanup_sessions.assert_not_called()

    def test_rejects_invalid_arguments(self) -> None:
        for arguments in (
            {"dry_run": "false"},
            {"dry_run": 0},
            {"dry_run": None},
            {"workspace": ""},
            {"workspace": "   "},
            {"workspace": 42},
            {"workspace": []},
            {"confirmed_session_ids": "a"},
            {"confirmed_session_ids": [""]},
            {"confirmed_session_ids": ["   "]},
            {"confirmed_session_ids": [42]},
            {"confirmed_session_ids": None},
            {"dry_run": False, "confirmed_session_ids": None},
            {"unexpected": True},
        ):
            with self.subTest(arguments=arguments):
                with self.assertRaises(mcp_server.RpcError) as caught:
                    mcp_server.call_tool("dsh_cleanup_sessions", arguments)
                self.assertEqual(caught.exception.code, -32602)
        self.client.cleanup_sessions.assert_not_called()

    def test_bridge_errors_are_mapped_and_redacted(self) -> None:
        self.client.cleanup_sessions.side_effect = mcp_server.BridgeRequestError(
            "CLEANUP_UNAVAILABLE",
            "The local DSH bridge returned HTTP 503 (CLEANUP_UNAVAILABLE).",
            status=503,
        )
        result = mcp_server.call_tool("dsh_cleanup_sessions", {})
        self.assertTrue(result.get("isError"))
        self.assertEqual(
            self._payload(result),
            {
                "ok": False,
                "error": "CLEANUP_UNAVAILABLE",
                "message": "The local DSH bridge returned HTTP 503 (CLEANUP_UNAVAILABLE).",
            },
        )

        self.client.cleanup_sessions.side_effect = mcp_server.BridgeRequestError(
            "BRIDGE_TIMEOUT", f"timed out while using token {self.token}"
        )
        result = mcp_server.call_tool("dsh_cleanup_sessions", {})
        text = result["content"][0]["text"]
        self.assertTrue(result.get("isError"))
        self.assertEqual(self._payload(result)["error"], "BRIDGE_TIMEOUT")
        self.assertNotIn(self.token, text)
        self.assertIn("[REDACTED]", text)

    def test_unexpected_client_errors_and_config_errors_are_mapped(self) -> None:
        self.client.cleanup_sessions.side_effect = RuntimeError("boom")
        result = mcp_server.call_tool("dsh_cleanup_sessions", {})
        self.assertTrue(result.get("isError"))
        self.assertEqual(self._payload(result)["error"], "BRIDGE_CLIENT_ERROR")
        self.assertNotIn("boom", result["content"][0]["text"])

        self.client.cleanup_sessions.side_effect = None
        with mock.patch.object(
            mcp_server,
            "load_bridge_config",
            side_effect=mcp_server.BridgeConfigError("Bridge config not found"),
        ):
            result = mcp_server.call_tool("dsh_cleanup_sessions", {})
        self.assertTrue(result.get("isError"))
        payload = self._payload(result)
        self.assertEqual(payload["error"], "BRIDGE_CONFIG_ERROR")
        self.assertIn("not found", payload["message"])


class CleanupClientTests(unittest.TestCase):
    def test_cleanup_request_body_and_path(self) -> None:
        config = mcp_server.BridgeConfig(
            host="127.0.0.1",
            port=17890,
            token="x" * 64,
            path=Path("commander-bridge.json"),
        )
        client = mcp_server.BridgeClient(config)
        with mock.patch.object(client, "_request", return_value={"ok": True}) as request:
            client.cleanup_sessions()
            request.assert_called_once_with(
                "POST",
                "/sessions/cleanup",
                body={"dry_run": True},
                timeout=120.0,
            )
            request.reset_mock()
            client.cleanup_sessions(
                dry_run=False,
                workspace="C:/work",
                confirmed_session_ids=["a"],
            )
            request.assert_called_once_with(
                "POST",
                "/sessions/cleanup",
                body={
                    "dry_run": False,
                    "workspace": "C:/work",
                    "confirmed_session_ids": ["a"],
                },
                timeout=120.0,
            )
            request.reset_mock()
            client.cleanup_sessions(
                dry_run=False,
                workspace="C:/work",
                confirmed_session_ids=["a", "b"],
            )
            request.assert_called_once_with(
                "POST",
                "/sessions/cleanup",
                body={
                    "dry_run": False,
                    "workspace": "C:/work",
                    "confirmed_session_ids": ["a", "b"],
                },
                timeout=120.0,
            )


class CodexCleanupToolTests(unittest.TestCase):
    def setUp(self) -> None:
        bridge_patch = mock.patch.object(mcp_server.codex_bridge, "CodexBridge")
        self.bridge_class = bridge_patch.start()
        self.addCleanup(bridge_patch.stop)
        self.bridge = self.bridge_class.return_value
        self.expected = {"ok": True, "dry_run": True, "candidates": []}
        self.bridge.cleanup_sessions.return_value = self.expected
        redaction_patch = mock.patch.object(mcp_server, "_redaction_token", return_value="t" * 64)
        redaction_patch.start()
        self.addCleanup(redaction_patch.stop)

    def _payload(self, result: dict) -> dict:
        return json.loads(result["content"][0]["text"])

    def test_codex_cleanup_sessions_forwards_min_age_sec(self) -> None:
        tool = next(tool for tool in mcp_server.TOOLS if tool["name"] == "codex_cleanup_sessions")
        properties = tool["inputSchema"]["properties"]
        self.assertEqual(
            set(properties),
            {"workspace", "keep_per_workspace", "dry_run", "hard_delete", "min_age_sec"},
        )
        self.assertEqual(properties["min_age_sec"]["type"], "number")
        self.assertEqual(properties["min_age_sec"]["minimum"], 0)
        self.assertEqual(properties["min_age_sec"]["default"], 60)
        self.assertIn("min_age_sec", mcp_server.CODEX_TOOL_ARGUMENTS["codex_cleanup_sessions"])

        result = mcp_server.call_tool("codex_cleanup_sessions", {})
        self.assertFalse(result.get("isError", False))
        self.assertEqual(self._payload(result), self.expected)
        self.bridge.cleanup_sessions.assert_called_once_with(
            workspace=None,
            keep_per_workspace=3,
            dry_run=True,
            hard_delete=False,
            min_age_sec=60.0,
        )

        self.bridge.cleanup_sessions.reset_mock()
        result = mcp_server.call_tool(
            "codex_cleanup_sessions",
            {
                "workspace": "C:/work",
                "keep_per_workspace": 0,
                "dry_run": False,
                "hard_delete": True,
                "min_age_sec": 120,
            },
        )
        self.assertFalse(result.get("isError", False))
        self.assertEqual(self._payload(result), self.expected)
        self.bridge.cleanup_sessions.assert_called_once_with(
            workspace="C:/work",
            keep_per_workspace=0,
            dry_run=False,
            hard_delete=True,
            min_age_sec=120.0,
        )

        self.bridge.cleanup_sessions.reset_mock()
        mcp_server.call_tool("codex_cleanup_sessions", {"min_age_sec": 0})
        self.bridge.cleanup_sessions.assert_called_once_with(
            workspace=None,
            keep_per_workspace=3,
            dry_run=True,
            hard_delete=False,
            min_age_sec=0.0,
        )

        self.bridge.cleanup_sessions.reset_mock()
        mcp_server.call_tool("codex_cleanup_sessions", {"min_age_sec": 1.5})
        self.bridge.cleanup_sessions.assert_called_once_with(
            workspace=None,
            keep_per_workspace=3,
            dry_run=True,
            hard_delete=False,
            min_age_sec=1.5,
        )

    def test_codex_cleanup_sessions_rejects_invalid_min_age_sec(self) -> None:
        for bad in (-1, -0.5, True, False, "60", None, [], float("nan"), float("inf"), float("-inf")):
            with self.subTest(min_age_sec=bad):
                with self.assertRaises(mcp_server.RpcError) as caught:
                    mcp_server.call_tool("codex_cleanup_sessions", {"min_age_sec": bad})
                self.assertEqual(caught.exception.code, -32602)
        self.bridge.cleanup_sessions.assert_not_called()


class CodexProviderPolicyToolTests(unittest.TestCase):
    def setUp(self) -> None:
        bridge_patch = mock.patch.object(mcp_server.codex_bridge, "CodexBridge")
        self.bridge_class = bridge_patch.start()
        self.addCleanup(bridge_patch.stop)
        self.bridge = self.bridge_class.return_value
        self.bridge.get_provider_policy.return_value = {
            "ok": True, "primary_provider": "codex", "fallback_provider": None,
        }
        self.bridge.set_provider_policy.return_value = {
            "ok": True, "primary_provider": "codex", "fallback_provider": "backup",
        }
        self.bridge.list_models.return_value = [
            {"id": "m", "provider": "codex"},
            {"id": "m", "provider": "backup"},
        ]
        redaction_patch = mock.patch.object(mcp_server, "_redaction_token", return_value="t" * 64)
        redaction_patch.start()
        self.addCleanup(redaction_patch.stop)

    def _payload(self, result: dict) -> dict:
        return json.loads(result["content"][0]["text"])

    def test_provider_policy_tools_are_registered_with_closed_schemas(self) -> None:
        tools = {tool["name"]: tool for tool in mcp_server.TOOLS}
        self.assertIn("codex_get_provider_policy", tools)
        self.assertIn("codex_set_provider_policy", tools)
        self.assertEqual(
            tools["codex_get_provider_policy"]["inputSchema"],
            {"type": "object", "properties": {}, "additionalProperties": False},
        )
        set_schema = tools["codex_set_provider_policy"]["inputSchema"]
        self.assertEqual(set(set_schema["properties"]), {"primary_provider", "fallback_provider"})
        self.assertNotIn("required", set_schema)
        self.assertEqual(mcp_server.CODEX_TOOL_ARGUMENTS["codex_get_provider_policy"], frozenset())
        self.assertEqual(
            mcp_server.CODEX_TOOL_ARGUMENTS["codex_set_provider_policy"],
            frozenset({"primary_provider", "fallback_provider"}),
        )

    def test_codex_get_provider_policy_returns_policy_without_arguments(self) -> None:
        result = mcp_server.call_tool("codex_get_provider_policy", {})
        self.assertFalse(result.get("isError", False))
        self.assertEqual(
            self._payload(result),
            {"ok": True, "primary_provider": "codex", "fallback_provider": None},
        )
        self.bridge.get_provider_policy.assert_called_once_with()

    def test_codex_set_provider_policy_forwards_arguments(self) -> None:
        result = mcp_server.call_tool(
            "codex_set_provider_policy", {"primary_provider": "codex", "fallback_provider": "backup"},
        )
        self.assertFalse(result.get("isError", False))
        self.assertEqual(
            self._payload(result),
            {"ok": True, "primary_provider": "codex", "fallback_provider": "backup"},
        )
        self.bridge.set_provider_policy.assert_called_once_with("codex", "backup")

        self.bridge.set_provider_policy.reset_mock()
        mcp_server.call_tool("codex_set_provider_policy", {"fallback_provider": None})
        self.bridge.set_provider_policy.assert_called_once_with(None, None)

        self.bridge.set_provider_policy.reset_mock()
        mcp_server.call_tool("codex_set_provider_policy", {"fallback_provider": ""})
        self.bridge.set_provider_policy.assert_called_once_with(None, "")

    def test_codex_set_provider_policy_rejects_unknown_args_and_bad_types(self) -> None:
        with self.assertRaises(mcp_server.RpcError) as extra:
            mcp_server.call_tool("codex_set_provider_policy", {"unknown": "x"})
        self.assertEqual(extra.exception.code, -32602)
        for arguments in (
            {"primary_provider": 7},
            {"primary_provider": ["codex"]},
            {"fallback_provider": 5},
            {"fallback_provider": True},
            {"fallback_provider": ["backup"]},
        ):
            with self.subTest(arguments=arguments):
                with self.assertRaises(mcp_server.RpcError) as caught:
                    mcp_server.call_tool("codex_set_provider_policy", arguments)
                self.assertEqual(caught.exception.code, -32602)
        self.bridge.set_provider_policy.assert_not_called()


if __name__ == "__main__":
    unittest.main()
