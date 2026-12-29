"""Unit tests for the background wait CLI logic."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import unittest
from typing import Any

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
    def __init__(self, clock: _Clock, responses: list[dict[str, Any]], advance: float = 0.0) -> None:
        self.clock = clock
        self.responses = responses
        self.advance = advance
        self.calls: list[tuple[str, float]] = []

    def wait_session(self, session_id: str, timeout_sec: float) -> dict[str, Any]:
        self.calls.append((session_id, timeout_sec))
        self.clock.now += self.advance
        return self.responses.pop(0)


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


if __name__ == "__main__":
    unittest.main()
