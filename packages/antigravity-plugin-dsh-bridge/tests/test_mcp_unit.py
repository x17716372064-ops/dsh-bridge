"""Unit tests for the pure-Python MCP server helpers."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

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
        self.assertEqual(result["serverInfo"], {"name": "dsh-bridge", "version": "0.1.0"})
        self.assertFalse(result["capabilities"]["tools"]["listChanged"])
        self.assertIn("two automatic repair rounds", result["instructions"])

        fallback = mcp_server._initialize({"protocolVersion": "1999-01-01"})
        self.assertEqual(fallback["protocolVersion"], mcp_server.DEFAULT_PROTOCOL_VERSION)
        self.assertEqual(mcp_server._initialize(None)["protocolVersion"], mcp_server.DEFAULT_PROTOCOL_VERSION)
        with self.assertRaises(mcp_server.RpcError):
            mcp_server._initialize("not-an-object")

    def test_tool_catalog_is_minimal_and_closed(self) -> None:
        self.assertEqual(
            [tool["name"] for tool in mcp_server.TOOLS],
            ["dsh_health", "dsh_list_sessions", "dsh_send_task", "dsh_wait_session"],
        )
        for tool in mcp_server.TOOLS:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertFalse(tool["inputSchema"]["additionalProperties"])

        send_schema = next(tool for tool in mcp_server.TOOLS if tool["name"] == "dsh_send_task")["inputSchema"]
        self.assertEqual(set(send_schema["required"]), {"session_id", "prompt"})
        self.assertEqual(send_schema["properties"]["wait"], {
            "type": "boolean",
            "default": True,
            "description": send_schema["properties"]["wait"]["description"],
        })
        self.assertEqual(send_schema["properties"]["timeout_sec"]["minimum"], 0.1)
        self.assertEqual(send_schema["properties"]["timeout_sec"]["maximum"], 86400.0)

    def test_unknown_tool_and_bad_arguments_are_rpc_errors(self) -> None:
        with self.assertRaises(mcp_server.RpcError) as unknown:
            mcp_server.call_tool("no_such_tool", {})
        self.assertEqual(unknown.exception.code, -32602)
        with self.assertRaises(mcp_server.RpcError) as extra:
            mcp_server.call_tool("dsh_health", {"unexpected": True})
        self.assertEqual(extra.exception.code, -32602)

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


if __name__ == "__main__":
    unittest.main()
