"""Unit tests for the background wait CLI logic."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from typing import Any
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parent.parent / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import wait_cli  # noqa: E402


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _FakeWaitClient:
    def __init__(
        self,
        clock: _Clock,
        responses: list[dict[str, Any] | wait_cli.BridgeRequestError],
        advance: float = 0.0,
        *,
        session_present: bool = True,
        session_status: str = "running",
    ) -> None:
        self.clock = clock
        self.responses = responses
        self.advance = advance
        self.session_present = session_present
        self.session_status = session_status
        self.calls: list[tuple[str, float]] = []
        self.session_queries: list[str] = []

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        self.session_queries.append(session_id)
        if not self.session_present:
            return None
        return {"id": session_id, "status": self.session_status}

    def wait_session(self, session_id: str, timeout_sec: float) -> dict[str, Any]:
        self.calls.append((session_id, timeout_sec))
        self.clock.now += self.advance
        response = self.responses.pop(0)
        if isinstance(response, wait_cli.BridgeRequestError):
            raise response
        return response


class WaitForCompletionTests(unittest.TestCase):
    def test_segments_are_capped_at_120_seconds_and_stop_when_completed(self) -> None:
        clock = _Clock()
        client = _FakeWaitClient(
            clock,
            [
                {"ok": True, "session_id": "s", "status": "running", "completed": False, "timed_out": True},
                {"ok": True, "session_id": "s", "status": "idle", "completed": True, "last_assistant_message": "done"},
            ],
        )
        outcome = wait_cli.wait_for_completion(client, "s", 3600.0, clock=clock)
        self.assertEqual([timeout for _, timeout in client.calls], [120.0, 120.0])
        self.assertEqual(outcome.exit_code, 0)
        self.assertEqual(outcome.segments, 2)
        self.assertEqual(outcome.payload["last_assistant_message"], "done")

    def test_overall_timeout_shrinks_the_final_segment(self) -> None:
        clock = _Clock()
        client = _FakeWaitClient(
            clock,
            [
                {"ok": True, "session_id": "s", "status": "running", "completed": False, "timed_out": True},
                {"ok": True, "session_id": "s", "status": "running", "completed": False, "timed_out": True},
            ],
            advance=120.0,
        )
        outcome = wait_cli.wait_for_completion(client, "s", 200.0, clock=clock)
        self.assertEqual([timeout for _, timeout in client.calls], [120.0, 80.0])
        self.assertEqual(outcome.exit_code, 1)
        self.assertEqual(outcome.segments, 2)
        self.assertIs(outcome.payload["timed_out"], True)

    def test_input_required_stops_immediately(self) -> None:
        clock = _Clock()
        client = _FakeWaitClient(
            clock,
            [
                {
                    "ok": True,
                    "session_id": "s",
                    "status": "running",
                    "completed": False,
                    "timed_out": False,
                    "input_required": True,
                }
            ],
        )
        outcome = wait_cli.wait_for_completion(client, "s", 3600.0, clock=clock)
        self.assertEqual(outcome.exit_code, 2)
        self.assertEqual(outcome.segments, 1)
        self.assertEqual(len(client.calls), 1)

    def test_unexpected_incomplete_response_stops_the_loop(self) -> None:
        clock = _Clock()
        client = _FakeWaitClient(
            clock,
            [{"ok": True, "session_id": "s", "status": "running", "completed": False}],
        )
        outcome = wait_cli.wait_for_completion(client, "s", 3600.0, clock=clock)
        self.assertEqual(outcome.exit_code, 1)
        self.assertEqual(outcome.segments, 1)
        self.assertEqual(len(client.calls), 1)

    def test_completed_while_running_is_not_success(self) -> None:
        clock = _Clock()
        client = _FakeWaitClient(
            clock,
            [{"ok": True, "session_id": "s", "status": "running", "completed": True}],
        )
        outcome = wait_cli.wait_for_completion(client, "s", 3600.0, clock=clock)
        self.assertEqual(outcome.exit_code, 1)
        self.assertEqual(outcome.segments, 1)
        self.assertEqual(len(client.calls), 1)

    def test_timeout_argument_validation(self) -> None:
        for value in ("abc", "0", "-1", "86401", "nan", "inf"):
            with self.subTest(value=value):
                with self.assertRaises(argparse.ArgumentTypeError):
                    wait_cli._timeout_argument(value)
        self.assertEqual(wait_cli._timeout_argument("3600"), 3600.0)
        parser = wait_cli.build_parser()
        args = parser.parse_args([])
        self.assertIsNone(args.session)
        self.assertEqual(args.timeout, 3600.0)
        self.assertEqual(args.backend, "dsh")
        self.assertEqual(parser.parse_args(["--backend", "codex"]).backend, "codex")
        self.assertEqual(parser.parse_args(["--backend", "dsh"]).backend, "dsh")
        with self.assertRaises(SystemExit):
            parser.parse_args(["--backend", "other"])

    def test_bridge_timeout_checks_session_and_continues(self) -> None:
        for status in ("running", "idle"):
            with self.subTest(status=status):
                clock = _Clock()
                client = _FakeWaitClient(
                    clock,
                    [
                        wait_cli.BridgeRequestError("BRIDGE_TIMEOUT", "one long poll timed out"),
                        {
                            "ok": True,
                            "session_id": "s",
                            "status": "idle",
                            "completed": True,
                            "last_assistant_message": "done",
                        },
                    ],
                    advance=15.0,
                    session_status=status,
                )
                outcome = wait_cli.wait_for_completion(client, "s", 3600.0, clock=clock)
                self.assertEqual(outcome.exit_code, 0)
                self.assertEqual(outcome.segments, 2)
                self.assertEqual(outcome.payload["last_assistant_message"], "done")
                self.assertEqual(len(client.calls), 2)
                self.assertEqual(client.session_queries, ["s"])

    def test_bridge_timeout_when_budget_is_exhausted_is_not_hidden(self) -> None:
        clock = _Clock()
        client = _FakeWaitClient(
            clock,
            [wait_cli.BridgeRequestError("BRIDGE_TIMEOUT", "timed out")],
            advance=150.0,
        )
        with self.assertRaises(wait_cli.BridgeRequestError) as caught:
            wait_cli.wait_for_completion(client, "s", 100.0, clock=clock)
        self.assertEqual(caught.exception.code, "BRIDGE_TIMEOUT")
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.session_queries, [])

    def test_bridge_timeout_for_missing_session_is_not_retried(self) -> None:
        clock = _Clock()
        client = _FakeWaitClient(
            clock,
            [wait_cli.BridgeRequestError("BRIDGE_TIMEOUT", "timed out")],
            advance=10.0,
            session_present=False,
        )
        with self.assertRaises(wait_cli.BridgeRequestError) as caught:
            wait_cli.wait_for_completion(client, "s", 3600.0, clock=clock)
        self.assertEqual(caught.exception.code, "SESSION_NOT_FOUND")
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.session_queries, ["s"])

    def test_other_bridge_errors_are_not_swallowed(self) -> None:
        clock = _Clock()
        client = _FakeWaitClient(
            clock,
            [wait_cli.BridgeRequestError("TEMPORARY_FAILURE", "temporary failure")],
        )
        with self.assertRaises(wait_cli.BridgeRequestError) as caught:
            wait_cli.wait_for_completion(client, "s", 3600.0, clock=clock)
        self.assertEqual(caught.exception.code, "TEMPORARY_FAILURE")
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.session_queries, [])

    def test_unexpected_session_status_after_timeout_is_not_retried(self) -> None:
        clock = _Clock()
        client = _FakeWaitClient(
            clock,
            [wait_cli.BridgeRequestError("BRIDGE_TIMEOUT", "timed out")],
            advance=10.0,
            session_status="unknown",
        )
        with self.assertRaises(wait_cli.BridgeRequestError) as caught:
            wait_cli.wait_for_completion(client, "s", 3600.0, clock=clock)
        self.assertEqual(caught.exception.code, "BRIDGE_PROTOCOL_ERROR")
        self.assertEqual(len(client.calls), 1)


class CodexWaitClientTests(unittest.TestCase):
    def test_adapter_get_session_and_error_translation(self) -> None:
        class FakeBridge:
            def list_sessions(self) -> list[dict[str, Any]]:
                return [{"id": "codex-a", "status": "running"}]

            def wait_session(self, session_id: str, timeout_sec: float) -> dict[str, Any]:
                raise wait_cli.codex_bridge.CodexBridgeError(
                    "SESSION_NOT_FOUND", f"Session '{session_id}' was not found."
                )

        client = wait_cli.CodexWaitClient(FakeBridge())
        self.assertEqual(client.get_session("codex-a"), {"id": "codex-a", "status": "running"})
        self.assertIsNone(client.get_session("missing"))
        with self.assertRaises(wait_cli.BridgeRequestError) as caught:
            client.wait_session("codex-a", 1.0)
        self.assertEqual(caught.exception.code, "SESSION_NOT_FOUND")
        self.assertIn("was not found", caught.exception.message)

    def test_adapter_get_session_translates_errors(self) -> None:
        class BrokenBridge:
            def list_sessions(self) -> list[dict[str, Any]]:
                raise wait_cli.codex_bridge.CodexBridgeError("STATE_CORRUPT", "Bridge state is not valid JSON.")

        client = wait_cli.CodexWaitClient(BrokenBridge())
        with self.assertRaises(wait_cli.BridgeRequestError) as caught:
            client.get_session("codex-a")
        self.assertEqual(caught.exception.code, "STATE_CORRUPT")


class CodexBackendMainTests(unittest.TestCase):
    session_id = "codex-session"

    def _write_state(
        self,
        home: Path,
        *,
        turn_status: str,
        message: str = "",
        bind: bool = True,
    ) -> None:
        state = {
            "version": 1,
            "default_workspace": None,
            "default_session_id": self.session_id if bind else None,
            "pending_sessions": {
                self.session_id: {
                    "session_id": self.session_id,
                    "title": "Codex wait test",
                    "workspace": str(home),
                }
            },
            "session_models": {},
            "last_turn": {
                self.session_id: {
                    "turn_id": "turn-1",
                    "status": turn_status,
                    "started_at": 1,
                    "finished_at": 2 if turn_status != "running" else None,
                    "last_assistant_message": message,
                    "error": None,
                    "returncode": 0,
                }
            },
            "aliases": {},
            "deleted_sessions": {},
        }
        (home / "commander-bridge.json").write_text(
            json.dumps(state, ensure_ascii=False), encoding="utf-8"
        )

    def _run(self, home: Path, argv: list[str]) -> tuple[int, dict[str, Any]]:
        output = io.StringIO()
        with mock.patch.dict(os.environ, {"DSH_BRIDGE_CODEX_HOME": str(home)}):
            with contextlib.redirect_stdout(output):
                code = wait_cli.main(argv)
        return code, json.loads(output.getvalue())

    def test_codex_backend_completes_from_default_binding(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self._write_state(home, turn_status="completed", message="codex done")
            code, payload = self._run(home, ["--backend", "codex", "--timeout", "5"])
        self.assertEqual(code, 0)
        self.assertIs(payload["completed"], True)
        self.assertEqual(payload["status"], "idle")
        self.assertEqual(payload["session_id"], self.session_id)
        self.assertEqual(payload["last_assistant_message"], "codex done")
        self.assertGreaterEqual(payload["segments"], 1)
        self.assertNotIn("token", payload)

    def test_codex_backend_running_session_times_out_with_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self._write_state(home, turn_status="running")
            code, payload = self._run(home, ["--backend", "codex", "--timeout", "0.3"])
        self.assertEqual(code, 1)
        self.assertIs(payload["timed_out"], True)
        self.assertIs(payload["completed"], False)
        self.assertEqual(payload["status"], "running")
        self.assertEqual(payload["session_id"], self.session_id)
        self.assertGreater(payload["total_elapsed_sec"], 0)

    def test_codex_backend_without_binding_is_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self._write_state(home, turn_status="completed", bind=False)
            code, payload = self._run(home, ["--backend", "codex", "--timeout", "5"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["ok"], False)
        self.assertEqual(payload["error"], "NO_BOUND_SESSION")

    def test_codex_backend_binding_failure_is_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            error = wait_cli.codex_bridge.CodexBridgeError("STATE_READ_FAILED", "Unable to read bridge state.")
            with mock.patch.object(wait_cli.codex_bridge, "get_binding", side_effect=error):
                code, payload = self._run(home, ["--backend", "codex", "--timeout", "5"])
        self.assertEqual(code, 1)
        self.assertEqual(payload["ok"], False)
        self.assertEqual(payload["error"], "STATE_READ_FAILED")


if __name__ == "__main__":
    unittest.main()
