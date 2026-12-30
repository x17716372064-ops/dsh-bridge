#!/usr/bin/env python3
"""Background waiter for one DeepSeek Harness or Codex session.

The MCP tool dsh_wait_session performs one bounded wait (at most 120 seconds),
so a model tool call never sits past Antigravity's MCP timeout. This CLI is the
native background-task companion: it calls the bridge's /wait in 120-second
segments until the session is complete, input is required, or the overall
--timeout expires. It prints one redacted JSON summary and exits:

    0  completed=true (status=idle)
    1  bridge error, unexpected response, or overall timeout
    2  input_required=true; a human must approve/answer in DeepSeek Harness

`--session` is optional; without it the persisted default session binding is
used. `--backend codex` selects the local CodexBridge adapter and its persisted
Codex binding; it never talks to the DSH HTTP bridge. The bridge token stays in
the config file and is redacted from stdout.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Protocol

try:
    from . import codex_bridge
    from .mcp_server import (
        DEFAULT_WAIT_CLI_TIMEOUT_SEC,
        MAX_TIMEOUT_SEC,
        WAIT_CLI_SEGMENT_SEC,
        BridgeClient,
        BridgeConfigError,
        BridgeRequestError,
        load_bridge_config,
        redact,
    )
except ImportError:  # Running as `python server/wait_cli.py`.
    import codex_bridge  # type: ignore[no-redef]
    from mcp_server import (  # type: ignore[no-redef]
        DEFAULT_WAIT_CLI_TIMEOUT_SEC,
        MAX_TIMEOUT_SEC,
        WAIT_CLI_SEGMENT_SEC,
        BridgeClient,
        BridgeConfigError,
        BridgeRequestError,
        load_bridge_config,
        redact,
    )


class WaitClient(Protocol):
    def get_session(self, session_id: str) -> dict[str, Any] | None:
        ...

    def wait_session(self, session_id: str, timeout_sec: float) -> dict[str, Any]:
        ...


class CodexWaitClient:
    """Thin WaitClient adapter over codex_bridge.CodexBridge."""

    def __init__(self, bridge: codex_bridge.CodexBridge | None = None) -> None:
        self._bridge = codex_bridge.CodexBridge() if bridge is None else bridge

    @staticmethod
    def _translate(error: codex_bridge.CodexBridgeError) -> BridgeRequestError:
        return BridgeRequestError(error.code, error.message)

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        try:
            sessions = self._bridge.list_sessions()
        except codex_bridge.CodexBridgeError as error:
            raise self._translate(error) from None
        for session in sessions:
            if isinstance(session, dict) and session.get("id") == session_id:
                return session
        return None

    def wait_session(self, session_id: str, timeout_sec: float) -> dict[str, Any]:
        try:
            return self._bridge.wait_session(session_id, timeout_sec)
        except codex_bridge.CodexBridgeError as error:
            raise self._translate(error) from None


def _codex_wait_client() -> CodexWaitClient:
    return CodexWaitClient()


@dataclass(frozen=True, slots=True)
class WaitOutcome:
    payload: dict[str, Any]
    exit_code: int
    segments: int


def wait_for_completion(
    client: WaitClient,
    session_id: str,
    timeout_sec: float,
    *,
    segment_sec: float = WAIT_CLI_SEGMENT_SEC,
    clock: Callable[[], float] = time.monotonic,
) -> WaitOutcome:
    """Call /wait repeatedly in bounded segments until the session settles."""
    started = clock()
    deadline = started + timeout_sec
    segments = 0
    last: dict[str, Any] | None = None
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            if last is None:
                last = {
                    "ok": True,
                    "session_id": session_id,
                    "status": "running",
                    "completed": False,
                    "timed_out": True,
                    "elapsed_sec": 0.0,
                }
            return WaitOutcome(last, 1, segments)
        segment = min(segment_sec, remaining)
        segments += 1
        try:
            last = client.wait_session(session_id, segment)
        except BridgeRequestError as error:
            if error.code != "BRIDGE_TIMEOUT":
                raise
            # A single long-poll can time out at the HTTP layer while the task is
            # still healthy. Only swallow it while the overall budget remains,
            # and only after confirming the session still exists.
            if clock() >= deadline:
                raise
            session = client.get_session(session_id)
            if session is None:
                raise BridgeRequestError(
                    "SESSION_NOT_FOUND",
                    f"Session '{session_id}' no longer exists; cannot continue waiting.",
                ) from None
            status = session.get("status")
            if status not in {"idle", "running"}:
                raise BridgeRequestError(
                    "BRIDGE_PROTOCOL_ERROR",
                    f"The session list returned an unexpected status for '{session_id}'.",
                )
            if clock() >= deadline:
                raise
            continue
        if last.get("completed") is True:
            # Completion is only trustworthy when the session is actually idle.
            return WaitOutcome(last, 0 if last.get("status") == "idle" else 1, segments)
        if last.get("input_required") is True:
            return WaitOutcome(last, 2, segments)
        if last.get("timed_out") is not True:
            return WaitOutcome(last, 1, segments)
        if clock() >= deadline:
            return WaitOutcome(last, 1, segments)


def _timeout_argument(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as error:
        raise argparse.ArgumentTypeError("timeout must be a number") from error
    if not math.isfinite(value) or value <= 0 or value > MAX_TIMEOUT_SEC:
        raise argparse.ArgumentTypeError(f"timeout must be > 0 and <= {int(MAX_TIMEOUT_SEC)} seconds")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Wait for a DeepSeek Harness or Codex session via the local bridge, in 120-second "
            "segments, and print one redacted JSON summary."
        ),
    )
    parser.add_argument(
        "--backend",
        choices=("dsh", "codex"),
        default="dsh",
        help="Session backend to wait on: dsh (default) or codex.",
    )
    parser.add_argument(
        "--session",
        default=None,
        help="Session id; omitted means use the persisted default binding of the selected backend.",
    )
    parser.add_argument(
        "--timeout",
        type=_timeout_argument,
        default=DEFAULT_WAIT_CLI_TIMEOUT_SEC,
        help="Overall wait budget in seconds (default 3600).",
    )
    return parser


def _print_summary(payload: dict[str, Any], token: str | None) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    print(redact(text, token), flush=True)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    started = time.monotonic()
    token: str | None = None
    try:
        session_id = args.session.strip() if isinstance(args.session, str) else ""
        client: WaitClient
        if args.backend == "codex":
            client = _codex_wait_client()
            if not session_id:
                binding = codex_bridge.get_binding()
                candidate = binding.get("default_session_id")
                session_id = candidate if isinstance(candidate, str) and candidate.strip() else ""
        else:
            config = load_bridge_config()
            token = config.token
            client = BridgeClient(config)
            if not session_id:
                binding = client.get_binding()
                candidate = binding.get("default_session_id")
                session_id = candidate if isinstance(candidate, str) and candidate.strip() else ""
        if not session_id:
            _print_summary(
                {
                    "ok": False,
                    "error": "NO_BOUND_SESSION",
                    "message": "No --session was supplied and no default session is bound.",
                    "total_elapsed_sec": round(time.monotonic() - started, 3),
                },
                token,
            )
            return 1
        outcome = wait_for_completion(client, session_id, args.timeout)
        payload = {
            **outcome.payload,
            "segments": outcome.segments,
            "total_elapsed_sec": round(time.monotonic() - started, 3),
        }
        _print_summary(payload, token)
        return outcome.exit_code
    except BridgeConfigError as error:
        _print_summary(
            {
                "ok": False,
                "error": "BRIDGE_CONFIG_ERROR",
                "message": redact(str(error), None),
                "total_elapsed_sec": round(time.monotonic() - started, 3),
            },
            token,
        )
        return 1
    except codex_bridge.CodexBridgeError as error:
        _print_summary(
            {
                "ok": False,
                "error": error.code,
                "message": error.message,
                "total_elapsed_sec": round(time.monotonic() - started, 3),
            },
            token,
        )
        return 1
    except BridgeRequestError as error:
        _print_summary(
            {
                "ok": False,
                "error": error.code,
                "message": error.message,
                "total_elapsed_sec": round(time.monotonic() - started, 3),
            },
            token,
        )
        return 1
    except KeyboardInterrupt:
        _print_summary(
            {
                "ok": False,
                "error": "INTERRUPTED",
                "message": "The background wait was interrupted.",
                "total_elapsed_sec": round(time.monotonic() - started, 3),
            },
            token,
        )
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
