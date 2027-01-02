"""Tests for bridge_cli and the GET-only retry policy in mcp_server."""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
import urllib.error
from typing import Any
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parent.parent / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import bridge_cli  # noqa: E402
import mcp_server  # noqa: E402

TOKEN = "unit-test-token-9c41e2a7b8d34f60"
SPECIAL_TOKEN = 'unit-"q"\\b'


def _run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = bridge_cli.main(argv)
    return code, out.getvalue(), err.getvalue()


def _run_strict_utf8(argv: list[str]) -> tuple[int, bytes, str]:
    raw = io.BytesIO()
    stdout = io.TextIOWrapper(raw, encoding="utf-8", errors="strict")
    err = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(err):
        code = bridge_cli.main(argv)
    stdout.flush()
    output = raw.getvalue()
    stdout.detach()
    return code, output, err.getvalue()


def _all_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        strings: list[str] = []
        for key, item in value.items():
            strings.extend(_all_strings(key))
            strings.extend(_all_strings(item))
        return strings
    if isinstance(value, list):
        strings = []
        for item in value:
            strings.extend(_all_strings(item))
        return strings
    return []


def _config(port: int = 17890) -> mcp_server.BridgeConfig:
    return mcp_server.BridgeConfig(host="127.0.0.1", port=port, token=TOKEN, path=Path("cfg.json"))


class RetryTests(unittest.TestCase):
    def test_get_health_retries_once_but_post_send_never_retries(self) -> None:
        opener = mock.MagicMock()
        opener.open.side_effect = [ConnectionResetError("reset"), io.BytesIO(b'{"ok": true}')]
        with mock.patch.object(mcp_server, "_OPENER", opener), mock.patch.object(mcp_server.time, "sleep") as sleep:
            self.assertTrue(mcp_server.BridgeClient(_config()).health()["ok"])
        self.assertEqual((opener.open.call_count, sleep.call_args), (2, mock.call(0.25)))

        opener = mock.MagicMock()
        opener.open.side_effect = ConnectionResetError("reset")
        with mock.patch.object(mcp_server, "_OPENER", opener), mock.patch.object(mcp_server.time, "sleep") as sleep:
            with self.assertRaises(mcp_server.BridgeRequestError):
                mcp_server.BridgeClient(_config()).send_task("session-1", "go")
        self.assertEqual((opener.open.call_count, sleep.call_count), (1, 0))

    def test_get_retries_at_most_twice_with_exact_backoffs(self) -> None:
        opener = mock.MagicMock()
        opener.open.side_effect = [ConnectionResetError("a"), http.client.RemoteDisconnected("b"), ConnectionAbortedError("c")]
        with mock.patch.object(mcp_server, "_OPENER", opener), mock.patch.object(mcp_server.time, "sleep") as sleep:
            with self.assertRaises(mcp_server.BridgeRequestError):
                mcp_server.BridgeClient(_config()).health()
        self.assertEqual((opener.open.call_count, [call.args[0] for call in sleep.call_args_list]), (3, [0.25, 0.6]))

    def test_wait_timeout_and_http_errors_never_retry(self) -> None:
        http_error = urllib.error.HTTPError("http://127.0.0.1:17890/health", 500, "err", {}, io.BytesIO(b'{"error":"BOOM"}'))
        cases = [
            (lambda c: c.wait_session("s1", 5.0), ConnectionResetError("reset"), "BRIDGE_UNAVAILABLE"),
            (lambda c: c.health(), TimeoutError("slow"), "BRIDGE_TIMEOUT"),
            (lambda c: c.health(), http_error, "BOOM"),
        ]
        for call, failure, expected in cases:
            with self.subTest(expected=expected):
                opener = mock.MagicMock()
                opener.open.side_effect = failure
                with mock.patch.object(mcp_server, "_OPENER", opener), mock.patch.object(mcp_server.time, "sleep") as sleep:
                    with self.assertRaises(mcp_server.BridgeRequestError) as caught:
                        call(mcp_server.BridgeClient(_config()))
                self.assertEqual((caught.exception.code, opener.open.call_count, sleep.call_count), (expected, 1, 0))

    def test_bare_get_wait_never_retries(self) -> None:
        opener = mock.MagicMock()
        opener.open.side_effect = ConnectionResetError("reset")
        with mock.patch.object(mcp_server, "_OPENER", opener), mock.patch.object(mcp_server.time, "sleep") as sleep:
            with self.assertRaises(mcp_server.BridgeRequestError):
                mcp_server.BridgeClient(_config())._request("GET", "/wait")
        self.assertEqual((opener.open.call_count, sleep.call_count), (1, 0))

    def test_urlerror_wrapping_non_transient_error_never_retries(self) -> None:
        opener = mock.MagicMock()
        opener.open.side_effect = urllib.error.URLError(PermissionError("denied"))
        with mock.patch.object(mcp_server, "_OPENER", opener), mock.patch.object(mcp_server.time, "sleep") as sleep:
            with self.assertRaises(mcp_server.BridgeRequestError) as caught:
                mcp_server.BridgeClient(_config()).health()
        self.assertEqual((caught.exception.code, opener.open.call_count, sleep.call_count), ("BRIDGE_UNAVAILABLE", 1, 0))

    def test_urlerror_wrapping_transient_connection_error_retries(self) -> None:
        opener = mock.MagicMock()
        opener.open.side_effect = [urllib.error.URLError(ConnectionResetError("reset")), io.BytesIO(b'{"ok": true}')]
        with mock.patch.object(mcp_server, "_OPENER", opener), mock.patch.object(mcp_server.time, "sleep") as sleep:
            self.assertTrue(mcp_server.BridgeClient(_config()).health()["ok"])
        self.assertEqual((opener.open.call_count, sleep.call_args), (2, mock.call(0.25)))


class CallTests(unittest.TestCase):
    def test_unknown_tool_invalid_json_non_object_and_both_sources_exit_two(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cases = [
                ["call", "nope"],
                ["call", "dsh_health", "--args", "{"],
                ["call", "dsh_health", "--args", "[]"],
                ["call", "dsh_health", "--args", "{}", "--args-file", str(Path(directory) / "args.json")],
            ]
            for argv in cases:
                with self.subTest(argv=argv):
                    code, out, err = _run(argv)
                    self.assertEqual(code, 2)
                    document = json.loads(out)
                    self.assertFalse(document["ok"])
                    self.assertIn("error", document)
                    self.assertNotIn("Traceback", out + err)

    def test_args_file_passes_chinese_quotes_and_newlines(self) -> None:
        workspace = 'D:/项目/"引用"/line1\nline2/中文'
        with tempfile.TemporaryDirectory() as directory:
            args_file = Path(directory) / "args.json"
            args_file.write_text(json.dumps({"workspace": workspace}, ensure_ascii=False), encoding="utf-8")
            with mock.patch.object(mcp_server, "load_bridge_config", return_value=_config()), mock.patch.object(mcp_server, "BridgeClient") as client:
                client.return_value.list_sessions.return_value = {"ok": True, "sessions": []}
                code, out, _ = _run(["call", "dsh_list_sessions", "--args-file", str(args_file)])
        self.assertEqual(code, 0)
        client.return_value.list_sessions.assert_called_once_with(workspace)
        self.assertTrue(json.loads(out)["ok"])


    def test_tool_level_error_exits_one_and_keeps_redaction(self) -> None:
        with mock.patch.object(mcp_server, "load_bridge_config", return_value=_config()), mock.patch.object(mcp_server, "BridgeClient") as client:
            client.return_value.health.side_effect = mcp_server.BridgeRequestError("BRIDGE_UNAVAILABLE", f"down {TOKEN}")
            code, out, _ = _run(["call", "dsh_health"])
        self.assertEqual((code, json.loads(out)["error"]), (1, "BRIDGE_UNAVAILABLE"))
        self.assertNotIn(TOKEN, out)

    def test_unknown_option_returns_json_without_echoing_argv_or_usage(self) -> None:
        secret = 'cli-secret-"quoted"-value'
        for argv in (["diagnose", "--secret", secret], ["call", "dsh_health", "--secret", secret]):
            with self.subTest(argv=argv):
                code, out, err = _run(argv)
                self.assertEqual(code, 2)
                self.assertEqual(err, "")
                document = json.loads(out)
                self.assertEqual((document["ok"], document["error"]), (False, "INVALID_ARGUMENTS"))
                for output in (out, err):
                    self.assertNotIn(secret, output)
                    self.assertNotIn("unrecognized arguments", output)
                    self.assertNotIn("usage:", output)

    def test_missing_args_file_does_not_echo_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "private-argument-file.json"
            code, out, err = _run(["call", "dsh_health", "--args-file", str(missing)])
        self.assertEqual(code, 2)
        self.assertEqual(err, "")
        document = json.loads(out)
        self.assertEqual(
            (document["ok"], document["error"], document["message"]),
            (False, "INVALID_ARGUMENTS", "Unable to read --args-file."),
        )
        self.assertNotIn(str(missing), out + err)
        self.assertNotIn("private-argument-file.json", out + err)

    @unittest.skipUnless(hasattr(sys, "set_int_max_str_digits"), "integer digit limits need Python 3.11+")
    def test_huge_integer_json_is_handled_as_invalid_arguments(self) -> None:
        raw = '{"n":' + ("1" * 5000) + "}"
        code, out, err = _run(["call", "dsh_health", "--args", raw])
        self.assertEqual(code, 2)
        self.assertEqual(err, "")
        document = json.loads(out)
        self.assertEqual((document["ok"], document["error"]), (False, "INVALID_ARGUMENTS"))
        self.assertNotIn("Traceback", out + err)

    def test_deeply_nested_json_is_handled_as_invalid_arguments(self) -> None:
        raw = ("[" * 2000) + ("]" * 2000)
        code, out, err = _run(["call", "dsh_health", "--args", raw])
        self.assertEqual(code, 2)
        self.assertEqual(err, "")
        document = json.loads(out)
        self.assertEqual((document["ok"], document["error"]), (False, "INVALID_ARGUMENTS"))
        self.assertNotIn("Traceback", out + err)

    def test_orphan_surrogate_argument_outputs_valid_json_under_strict_utf8(self) -> None:
        code, out, err = _run_strict_utf8(["call", "dsh_health", "--args", '{"\\ud800":true}'])
        self.assertEqual(code, 2)
        self.assertEqual(err, "")
        document = json.loads(out.decode("utf-8"))
        self.assertEqual((document["ok"], document["error"]), (False, "INVALID_TOOL_CALL"))

    def test_local_invoke_tool_errors_have_the_local_flag(self) -> None:
        result = mcp_server.invoke_tool("nope", {})
        self.assertTrue(result["isError"])
        self.assertTrue(result[mcp_server.LOCAL_TOOL_CALL_ERROR_FLAG])

    def test_backend_invalid_tool_call_code_still_exits_one(self) -> None:
        result = mcp_server._error_result(mcp_server.INVALID_TOOL_CALL_CODE, "backend rejected the call", TOKEN)
        with mock.patch.object(mcp_server, "invoke_tool", return_value=result):
            code, out, err = _run(["call", "dsh_health"])
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        self.assertEqual(json.loads(out)["error"], mcp_server.INVALID_TOOL_CALL_CODE)


class RedactionTests(unittest.TestCase):
    def _config(self) -> mcp_server.BridgeConfig:
        return mcp_server.BridgeConfig(host="127.0.0.1", port=17890, token=SPECIAL_TOKEN, path=Path("cfg.json"))

    def test_recursive_redaction_handles_quotes_and_backslashes(self) -> None:
        payload = {
            "message": f"prefix {SPECIAL_TOKEN} suffix",
            "nested": [{"value": SPECIAL_TOKEN}, {"deeper": [SPECIAL_TOKEN]}],
            "number": 3,
        }
        result = mcp_server._success_result(payload, SPECIAL_TOKEN)
        document = json.loads(result["content"][0]["text"])
        self.assertEqual(document["message"], "prefix [REDACTED] suffix")
        self.assertEqual(document["nested"][0]["value"], "[REDACTED]")
        self.assertEqual(document["nested"][1]["deeper"], ["[REDACTED]"])
        self.assertEqual(document["number"], 3)
        self.assertFalse(any(SPECIAL_TOKEN in text for text in _all_strings(document)))

    def test_dsh_tool_result_redacts_special_token(self) -> None:
        bridge = mock.MagicMock()
        bridge.health.return_value = {"ok": True, "message": f"dsh {SPECIAL_TOKEN}", "nested": [SPECIAL_TOKEN]}
        with mock.patch.object(mcp_server, "load_bridge_config", return_value=self._config()), mock.patch.object(
            mcp_server, "BridgeClient", return_value=bridge
        ):
            result = mcp_server.invoke_tool("dsh_health", {})
        document = json.loads(result["content"][0]["text"])
        self.assertEqual(document["message"], "dsh [REDACTED]")
        self.assertEqual(document["nested"], ["[REDACTED]"])
        self.assertFalse(any(SPECIAL_TOKEN in text for text in _all_strings(document)))

    def test_codex_tool_result_redacts_special_token(self) -> None:
        bridge = mock.MagicMock()
        bridge.health.return_value = {"ok": True, "message": f"codex {SPECIAL_TOKEN}", "nested": [SPECIAL_TOKEN]}
        with mock.patch.object(mcp_server, "load_bridge_config", return_value=self._config()), mock.patch.object(
            mcp_server.codex_bridge, "CodexBridge", return_value=bridge
        ):
            result = mcp_server.invoke_tool("codex_health", {})
        document = json.loads(result["content"][0]["text"])
        self.assertEqual(document["message"], "codex [REDACTED]")
        self.assertEqual(document["nested"], ["[REDACTED]"])
        self.assertFalse(any(SPECIAL_TOKEN in text for text in _all_strings(document)))

    def test_call_codex_health_redacts_with_invalid_port_config(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "commander-bridge.json"
            config.write_text(json.dumps({"host": "127.0.0.1", "port": 0, "token": SPECIAL_TOKEN}), encoding="utf-8")
            bridge = mock.MagicMock()
            bridge.health.return_value = {"ok": True, "message": f"codex {SPECIAL_TOKEN}", "nested": [SPECIAL_TOKEN]}
            with mock.patch.dict(os.environ, {"DSH_BRIDGE_CONFIG": str(config)}), mock.patch.object(
                mcp_server.codex_bridge, "CodexBridge", return_value=bridge
            ):
                code, out, err = _run(["call", "codex_health"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        document = json.loads(out)
        self.assertEqual(document["message"], "codex [REDACTED]")
        self.assertEqual(document["nested"], ["[REDACTED]"])
        self.assertFalse(any(SPECIAL_TOKEN in text for text in _all_strings(document)))


class DiagnoseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.config = self.tmp / "commander-bridge.json"

    def _env(self) -> Any:
        return mock.patch.dict(os.environ, {"DSH_BRIDGE_CONFIG": str(self.config), "DSH_BRIDGE_CODEX_BIN": str(self.tmp / "missing-codex"), "DSH_BRIDGE_CODEX_HOME": str(self.tmp / "codex-home")})

    def _write_config(self, port: int = 17890, token: str = TOKEN) -> None:
        self.config.write_text(json.dumps({"host": "127.0.0.1", "port": port, "token": token}), encoding="utf-8")

    def test_missing_config_layers_errors_without_token_or_traceback(self) -> None:
        with self._env():
            code, out, err = _run(["diagnose"])
        document = json.loads(out)
        self.assertEqual(code, 1)
        self.assertEqual(set(document["dsh_config"]), {"exists", "path", "valid", "error"})
        self.assertEqual((document["dsh_config"]["exists"], document["dsh_health"]["error"], document["codex_health"]["error"]), (False, "BRIDGE_CONFIG_ERROR", "CODEX_NOT_FOUND"))
        self.assertIn("config not found", document["hint"])
        self.assertNotIn(TOKEN, out)
        self.assertNotIn("Traceback", out + err)

    def test_unreachable_port_hint_when_codex_is_healthy(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self._write_config(port)
        real = mcp_server.invoke_tool
        fake = lambda name, arguments: mcp_server._success_result({"ok": True}, None) if name == "codex_health" else real(name, arguments)
        with self._env(), mock.patch.object(mcp_server, "invoke_tool", side_effect=fake), mock.patch.object(mcp_server.time, "sleep"):
            code, out, _ = _run(["diagnose"])
        document = json.loads(out)
        self.assertEqual((code, document["dsh_health"]["error"], document["codex_healthy"]), (1, "BRIDGE_UNAVAILABLE", True))
        self.assertIn("port is unreachable", document["hint"])
        self.assertNotIn(TOKEN, out)

    def test_401_hint_and_token_redaction(self) -> None:
        self._write_config()
        fake = lambda name, arguments: (
            {**mcp_server._success_result({"ok": False, "error": "UNAUTHORIZED", "message": "HTTP 401 " + TOKEN}, None), "isError": True}
            if name == "dsh_health" else mcp_server._success_result({"ok": True}, None)
        )
        with self._env(), mock.patch.object(mcp_server, "invoke_tool", side_effect=fake):
            code, out, _ = _run(["diagnose"])
        self.assertEqual(code, 1)
        self.assertIn("HTTP 401", json.loads(out)["hint"])
        self.assertNotIn(TOKEN, out)
        self.assertIn("[REDACTED]", out)

    def test_diagnose_redacts_special_token_with_invalid_port_config(self) -> None:
        self._write_config(port=0, token=SPECIAL_TOKEN)
        raw = {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "ok": False,
                            "error": "UNAUTHORIZED",
                            "message": "HTTP 401 " + SPECIAL_TOKEN,
                            "nested": [SPECIAL_TOKEN],
                        }
                    ),
                }
            ],
            "isError": True,
        }

        def fake(name: str, arguments: Any) -> dict[str, Any]:
            if name == "dsh_health":
                return raw
            return mcp_server._success_result({"ok": True}, SPECIAL_TOKEN)

        with self._env(), mock.patch.object(mcp_server, "invoke_tool", side_effect=fake):
            code, out, err = _run(["diagnose"])
        document = json.loads(out)
        self.assertEqual((code, document["ok"]), (1, False))
        self.assertFalse(document["dsh_config"]["valid"])
        self.assertEqual(document["dsh_health"]["message"], "HTTP 401 [REDACTED]")
        self.assertEqual(document["dsh_health"]["nested"], ["[REDACTED]"])
        self.assertIn("port", document["hint"])
        self.assertFalse(any(SPECIAL_TOKEN in text for text in _all_strings(document)))
        self.assertNotIn("Traceback", out + err)

    def test_missing_home_returns_invalid_config_and_exit_one(self) -> None:
        with mock.patch.dict(os.environ, {"DSH_BRIDGE_CONFIG": ""}), mock.patch.object(
            bridge_cli.Path, "home", side_effect=RuntimeError("home is missing")
        ):
            code, out, err = _run(["diagnose"])
        document = json.loads(out)
        config = document["dsh_config"]
        self.assertEqual(code, 1)
        self.assertEqual(set(config), {"exists", "path", "valid", "error"})
        self.assertEqual((config["exists"], config["valid"]), (False, False))
        self.assertEqual(config["error"], "Unable to resolve the bridge config path.")
        self.assertIn("Unable to resolve", document["hint"])
        self.assertFalse(document["ok"])
        self.assertNotIn("Traceback", out + err)

    def test_expanduser_failure_returns_invalid_config_and_exit_one(self) -> None:
        with mock.patch.dict(os.environ, {"DSH_BRIDGE_CONFIG": "~/private-bridge.json"}), mock.patch.object(
            bridge_cli.Path, "expanduser", side_effect=RuntimeError("home is missing")
        ):
            code, out, err = _run(["diagnose"])
        document = json.loads(out)
        config = document["dsh_config"]
        self.assertEqual(code, 1)
        self.assertEqual((config["exists"], config["valid"]), (False, False))
        self.assertEqual(config["error"], "Unable to resolve the bridge config path.")
        self.assertEqual(config["path"], "~/private-bridge.json")
        self.assertFalse(document["ok"])
        self.assertNotIn("Traceback", out + err)

    def test_codex_offline_hint_when_dsh_is_healthy(self) -> None:
        self._write_config()
        real = mcp_server.invoke_tool
        fake = lambda name, arguments: mcp_server._success_result({"ok": True}, None) if name == "dsh_health" else real(name, arguments)
        with self._env(), mock.patch.object(mcp_server, "invoke_tool", side_effect=fake):
            code, out, _ = _run(["diagnose"])
        document = json.loads(out)
        self.assertEqual((code, document["codex_health"]["error"]), (1, "CODEX_NOT_FOUND"))
        self.assertIn("Codex CLI missing", document["hint"])

    def test_both_healthy_reports_mcp_mount_state_unchecked(self) -> None:
        self._write_config()
        with self._env(), mock.patch.object(mcp_server, "invoke_tool", return_value=mcp_server._success_result({"ok": True}, None)):
            code, out, _ = _run(["diagnose"])
        document = json.loads(out)
        self.assertEqual((code, document["ok"]), (0, True))
        self.assertEqual(document["hint"], "DSH 与 Codex 后端均健康；Antigravity MCP 挂载状态未检查。")
        self.assertNotIn("not mounted", document["hint"])

    def test_diagnose_includes_codex_daemon_summary_without_token_and_offline_exit_zero(self) -> None:
        self._write_config()
        daemon_secret = "daemon-token-should-never-appear-5f7c"
        (self.tmp / "codex-home").mkdir(exist_ok=True)
        # Real discovery file with a token, but no daemon listening: status must be offline and redacted.
        (self.tmp / "codex-home" / "codex-daemon.json").write_text(
            json.dumps({"host": "127.0.0.1", "port": 1, "token": daemon_secret}), encoding="utf-8",
        )
        with self._env(), mock.patch.object(mcp_server, "invoke_tool", return_value=mcp_server._success_result({"ok": True}, None)):
            code, out, err = _run(["diagnose"])
        document = json.loads(out)
        self.assertEqual((code, document["ok"]), (0, True), "offline daemon must not change diagnose exit code")
        self.assertIn("codex_daemon", document)
        daemon = document["codex_daemon"]
        self.assertIs(daemon["running"], False)
        self.assertEqual(set(daemon), {"running", "pid", "daemon_version", "expected_version", "version_match", "active_turns", "queued_turns"})
        self.assertNotIn(daemon_secret, out)
        self.assertNotIn(TOKEN, out)
        self.assertNotIn("Traceback", out + err)
        for text in _all_strings(document):
            self.assertNotIn(daemon_secret, text)

    def test_diagnose_codex_daemon_online_summary_and_exception_fallback(self) -> None:
        self._write_config()
        online = {"running": True, "pid": 4242, "daemon_version": "0.4.8", "expected_version": "0.4.8",
                  "version_match": True, "active_turns": 1, "queued_turns": 0}
        status_mock = mock.MagicMock(return_value=online)
        with self._env(), mock.patch.object(bridge_cli.codex_bridge.CodexBridge, "get_daemon_status", status_mock), \
                mock.patch.object(mcp_server, "invoke_tool", return_value=mcp_server._success_result({"ok": True}, None)):
            code, out, _ = _run(["diagnose"])
        document = json.loads(out)
        self.assertEqual((code, document["codex_daemon"]), (0, online))
        status_mock.assert_called_once_with()
        # Exception path degrades to running False + error and still exits 0 when DSH/Codex healthy.
        with self._env(), mock.patch.object(bridge_cli.codex_bridge.CodexBridge, "get_daemon_status", side_effect=RuntimeError("boom")), \
                mock.patch.object(mcp_server, "invoke_tool", return_value=mcp_server._success_result({"ok": True}, None)):
            code2, out2, _ = _run(["diagnose"])
        document2 = json.loads(out2)
        self.assertEqual((code2, document2["ok"]), (0, True))
        self.assertEqual(document2["codex_daemon"], {"running": False, "error": "DAEMON_STATUS_FAILED:RuntimeError"})
        self.assertNotIn("boom", out2)

    def test_diagnose_redacts_daemon_token_even_if_status_contains_it(self) -> None:
        self._write_config()
        daemon_secret = 'daemon-"special"\\token'
        leaked = {"running": True, "pid": 1, "daemon_version": "0.4.8", "expected_version": "0.4.8",
                  "version_match": True, "active_turns": 1, "queued_turns": 2, "debug": daemon_secret}
        with self._env(), mock.patch.object(bridge_cli.codex_bridge.CodexBridge, "get_daemon_status", return_value=leaked), \
                mock.patch.object(mcp_server, "invoke_tool", return_value=mcp_server._success_result({"ok": True}, None)):
            code, out, _ = _run(["diagnose"])
        self.assertEqual(code, 0)
        daemon = json.loads(out)["codex_daemon"]
        self.assertEqual(daemon["active_turns"], 1)
        self.assertEqual(daemon["queued_turns"], 2)
        self.assertNotIn("debug", daemon)
        self.assertNotIn("special", out)
        self.assertNotIn(daemon_secret, out)


if __name__ == "__main__":
    unittest.main()
