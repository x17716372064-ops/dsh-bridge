"""Focused tests for the loopback Codex daemon (stdlib only)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = PLUGIN_ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_daemon as cd  # noqa: E402


class DaemonHarness(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="codex-daemon-test-")
        self.home = Path(self._tmp.name)
        self._daemons: list[cd.CodexDaemon] = []

    def tearDown(self) -> None:
        for daemon in self._daemons:
            daemon.stop("TEARDOWN")
        self._tmp.cleanup()

    def new_daemon(self, **kwargs) -> cd.CodexDaemon:
        kwargs.setdefault("poll_interval_sec", 0.01)
        kwargs.setdefault("idle_ttl_sec", 0)
        daemon = cd.CodexDaemon(self.home, **kwargs)
        self._daemons.append(daemon)
        return daemon

    @staticmethod
    def payload(turn_id: str, **overrides):
        data = {
            "turn_id": turn_id,
            "session_id": "session-a",
            "workspace": os.getcwd(),
            "model": "model-x",
            "provider": "provider-y",
            "reasoning_effort": "low",
            "prompt": "PROMPT_SENTINEL_never_logged",
            "timeout_sec": 20,
        }
        data.update(overrides)
        return data

    def request(self, daemon: cd.CodexDaemon, method: str, path: str, body=None, token: str | None = None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(f"http://127.0.0.1:{daemon.port}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def wait_turn(self, daemon, token, turn_id, statuses=("completed", "failed", "cancelled"), timeout=8.0):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            code, last = self.request(daemon, "GET", f"/turns/{turn_id}", token=token)
            self.assertEqual(code, 200, last)
            if last.get("status") in statuses:
                return last
            time.sleep(0.02)
        self.fail(f"turn {turn_id} did not settle: {last}")


class TestCodexDaemon(DaemonHarness):
    def test_health_is_public_and_contains_no_secrets(self) -> None:
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        daemon.start()
        code, body = self.request(daemon, "GET", "/health")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["daemon_version"], cd.DAEMON_VERSION)
        self.assertNotIn("token", body)
        self.assertNotIn("prompt", body)
        self.assertEqual(set(body), {"ok", "pid", "daemon_version", "uptime_sec", "active_turns", "queued_turns"})

    def test_discovery_file_is_private_and_loopback_only(self) -> None:
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        daemon.start()
        info = json.loads((self.home / "codex-daemon.json").read_text(encoding="utf-8"))
        self.assertEqual(info["host"], "127.0.0.1")
        self.assertEqual(info["daemon_version"], cd.DAEMON_VERSION)
        self.assertEqual(len(info["token"]), 64)
        self.assertRegex(info["token"], r"^[0-9a-f]{64}$")
        if os.name != "nt":
            self.assertEqual((self.home / "codex-daemon.json").stat().st_mode & 0o777, 0o600)

    def test_missing_or_wrong_bearer_is_rejected(self) -> None:
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        daemon.start()
        turn_id = str(uuid.uuid4())
        for path in ("/turns", "/shutdown", f"/turns/{turn_id}/cancel"):
            for token in (None, "0" * 64):
                with self.subTest(path=path, token=token):
                    code, body = self.request(daemon, "POST", path, self.payload(turn_id), token=token)
                    self.assertEqual(code, 401)
                    self.assertEqual(body["error"], "UNAUTHORIZED")

    def test_invalid_turn_id_and_missing_fields_are_400(self) -> None:
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        daemon.start()
        token = daemon.token
        bad_ids = ["not-a-uuid", str(uuid.uuid4()).upper(), str(uuid.uuid4()) + "0"]
        for bad in bad_ids:
            with self.subTest(turn_id=bad):
                code, body = self.request(daemon, "POST", "/turns", self.payload("bad"), token=token)
                self.assertEqual(code, 400, body)
                code, body = self.request(daemon, "POST", "/turns", self.payload(bad), token=token)
                self.assertEqual(code, 400, body)
        for field in ("session_id", "workspace", "model", "provider", "reasoning_effort", "prompt"):
            with self.subTest(field=field):
                data = self.payload(str(uuid.uuid4()))
                data.pop(field)
                code, body = self.request(daemon, "POST", "/turns", data, token=token)
                self.assertEqual(code, 400, body)
        code, _ = self.request(daemon, "POST", "/turns", self.payload(str(uuid.uuid4()), timeout_sec=-1), token=token)
        self.assertEqual(code, 400)

    def test_duplicate_turn_id_is_idempotent_and_not_respawned(self) -> None:
        spawns: list[str] = []

        def runner(argv, **options):
            spawns.append(argv[0])
            return subprocess.Popen(argv, **options)

        daemon = self.new_daemon(cmd=[sys.executable, "-c", "import time; time.sleep(0.25)"], runner=runner)
        daemon.start()
        token = daemon.token
        turn_id = str(uuid.uuid4())
        code, first = self.request(daemon, "POST", "/turns", self.payload(turn_id), token=token)
        self.assertEqual(code, 202)
        self.assertIn(first["status"], ("queued", "running"))
        code, second = self.request(daemon, "POST", "/turns", self.payload(turn_id), token=token)
        self.assertEqual(code, 202)
        self.assertEqual(second["turn_id"], turn_id)
        final = self.wait_turn(daemon, token, turn_id)
        self.assertEqual(final["status"], "completed")
        code, third = self.request(daemon, "POST", "/turns", self.payload(turn_id), token=token)
        self.assertEqual(code, 202)
        self.assertEqual(third["status"], "completed")
        self.assertEqual(len(spawns), 1)

    def test_same_session_serial_and_different_sessions_parallel(self) -> None:
        script = "import time; time.sleep(0.6)"
        daemon = self.new_daemon(cmd=[sys.executable, "-c", script])
        daemon.start()
        token = daemon.token
        a1, a2, b1 = (str(uuid.uuid4()) for _ in range(3))
        self.assertEqual(self.request(daemon, "POST", "/turns", self.payload(a1, session_id="s-a"), token=token)[0], 202)
        self.assertEqual(self.request(daemon, "POST", "/turns", self.payload(a2, session_id="s-a"), token=token)[0], 202)
        time.sleep(0.1)
        self.assertEqual(self.request(daemon, "POST", "/turns", self.payload(b1, session_id="s-b"), token=token)[0], 202)
        r1 = self.wait_turn(daemon, token, a1)
        r2 = self.wait_turn(daemon, token, a2)
        rb = self.wait_turn(daemon, token, b1)
        for result in (r1, r2, rb):
            self.assertEqual(result["status"], "completed")
        self.assertGreaterEqual(r2["started_at"], r1["finished_at"] - 0.001, "same session must serialize")
        self.assertLess(rb["started_at"], r1["finished_at"], "different sessions should overlap")
        self.assertNotIn("PROMPT_SENTINEL", json.dumps(r1))

    def test_timeout_kills_child_and_marks_turn_timeout(self) -> None:
        holders: list[subprocess.Popen] = []

        def runner(argv, **options):
            process = subprocess.Popen(argv, **options)
            holders.append(process)
            return process

        daemon = self.new_daemon(cmd=[sys.executable, "-c", "import time; time.sleep(30)"], runner=runner)
        daemon.start()
        token = daemon.token
        turn_id = str(uuid.uuid4())
        code, body = self.request(daemon, "POST", "/turns", self.payload(turn_id, timeout_sec=0.4), token=token)
        self.assertEqual(code, 202, body)
        result = self.wait_turn(daemon, token, turn_id, timeout=10)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "TURN_TIMEOUT")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and holders and holders[0].poll() is None:
            time.sleep(0.05)
        self.assertTrue(holders and holders[0].poll() is not None, "timed-out child must be terminated")

    def test_cancel_running_turn_terminates_child_and_marks_cancelled(self) -> None:
        holders: list[subprocess.Popen] = []

        def runner(argv, **options):
            process = subprocess.Popen(argv, **options)
            holders.append(process)
            return process

        daemon = self.new_daemon(cmd=[sys.executable, "-c", "import time; time.sleep(30)"], runner=runner)
        daemon.start()
        token = daemon.token
        turn_id = str(uuid.uuid4())
        self.assertEqual(self.request(daemon, "POST", "/turns", self.payload(turn_id, timeout_sec=30), token=token)[0], 202)
        self.wait_turn(daemon, token, turn_id, statuses=("running",))
        code, body = self.request(daemon, "POST", f"/turns/{turn_id}/cancel", token=token)
        self.assertEqual(code, 200, body)
        self.assertIn(body["status"], ("cancelling", "cancelled"))
        result = self.wait_turn(daemon, token, turn_id)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["error"], "CANCELLED")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not holders:
            time.sleep(0.05)
        self.assertTrue(holders, "cancel test child should have been spawned before cancel settled")
        while time.monotonic() < deadline and holders[0].poll() is None:
            time.sleep(0.05)
        self.assertTrue(holders[0].poll() is not None, "cancelled child must be terminated")

    def test_startup_recovery_marks_orphaned_turns_failed(self) -> None:
        state_path = self.home / "commander-bridge.json"
        state_path.write_text(json.dumps({
            "version": 1,
            "last_turn": {
                "s-running": {"turn_id": str(uuid.uuid4()), "status": "running"},
                "s-starting-fresh": {"turn_id": str(uuid.uuid4()), "status": "starting", "started_at": int(time.time() * 1000)},
                "s-starting-stale": {"turn_id": str(uuid.uuid4()), "status": "starting", "started_at": int(time.time() * 1000) - 3600_000},
                "s-done": {"turn_id": str(uuid.uuid4()), "status": "completed"},
            },
        }), encoding="utf-8")
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        daemon.start()
        recovered = json.loads(state_path.read_text(encoding="utf-8"))["last_turn"]
        for key in ("s-running", "s-starting-stale"):
            self.assertEqual(recovered[key]["status"], "failed")
            self.assertEqual(recovered[key]["error"], "DAEMON_RESTARTED_TURN_ABORTED")
        self.assertEqual(recovered["s-starting-fresh"]["status"], "starting", "fresh starting without pid must be skipped conservatively")
        self.assertEqual(recovered["s-done"]["status"], "completed")
        self.assertEqual([p.name for p in self.home.glob("*.tmp")], [])

    def test_windows_spawn_flags_use_no_window_only(self) -> None:
        captured: list[dict] = []

        class FakeStdin:
            def write(self, data):
                return len(data)
            def close(self):
                return None

        class FakeProcess:
            pid = 0
            returncode = 0
            stdin = FakeStdin()

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

            def communicate(self, input=None, timeout=None):
                return (b"", b"")

        def runner(argv, **options):
            captured.append(options)
            return FakeProcess()

        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"], runner=runner)
        daemon.start()
        turn_id = str(uuid.uuid4())
        self.assertEqual(self.request(daemon, "POST", "/turns", self.payload(turn_id), token=daemon.token)[0], 202)
        self.assertEqual(self.wait_turn(daemon, daemon.token, turn_id)["status"], "completed")
        if os.name == "nt":
            flags = captured[0]["creationflags"]
            self.assertTrue(flags & getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
            detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            self.assertFalse(flags & detached)
            self.assertEqual(flags, getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        self.assertNotIn("DETACHED_PROCESS", (SERVER_DIR / "codex_daemon.py").read_text(encoding="utf-8"))

    def test_idle_ttl_triggers_graceful_exit(self) -> None:
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"], idle_ttl_sec=0.2)
        daemon.start()
        self.assertTrue(daemon.wait(timeout=5), "daemon should stop after idle TTL")
        self.assertFalse((self.home / "codex-daemon.json").exists())
        self.assertTrue(daemon._stop_complete.is_set())

    def test_second_instance_lock_is_rejected(self) -> None:
        first = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        first.start()
        second = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        with self.assertRaises(cd.AlreadyRunningError):
            second.start()
        self.assertFalse(second._started)
        first.stop("TEST")
        third = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        third.start()
        self.assertTrue(third._started)

    def test_logs_rotate_within_two_mib_and_never_contain_token_or_prompt(self) -> None:
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        daemon.start()
        token = daemon.token
        turn_id = str(uuid.uuid4())
        self.assertEqual(self.request(daemon, "POST", "/turns", self.payload(turn_id), token=token)[0], 202)
        self.assertEqual(self.wait_turn(daemon, token, turn_id)["status"], "completed")
        # Force many sanitized log lines through the same writer to verify rotation bounds.
        for index in range(200):
            daemon._log.write("daemon_event", count=index)
        log_files = [self.home / "codex-daemon.log", self.home / "codex-daemon.log.1"]
        for path in log_files:
            if path.exists():
                self.assertLessEqual(path.stat().st_size, cd.LOG_MAX_BYTES)
                content = path.read_text(encoding="utf-8", errors="replace")
                self.assertNotIn(token, content)
                self.assertNotIn("PROMPT_SENTINEL", content)

        small = self.new_daemon(log_max_bytes=512)
        small_log = cd.DaemonLog(small.log_path, 512)
        for index in range(60):
            small_log.write("daemon_event", count=index)
        backup = small.log_path.with_name(small.log_path.name + ".1")
        self.assertTrue(backup.exists())
        self.assertLessEqual(small.log_path.stat().st_size, 512)
        self.assertLessEqual(backup.stat().st_size, 512)
        self.assertEqual(cd.LOG_MAX_BYTES, 2 * 1024 * 1024)

    def test_shutdown_endpoint_stops_daemon(self) -> None:
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        daemon.start()
        code, body = self.request(daemon, "POST", "/shutdown", token=daemon.token)
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertTrue(daemon.wait(timeout=5))


class TestReworkRegressions(DaemonHarness):
    """Reverse cases for the R2 P1/P2 rework: races, deadlines, recovery lock, log safety, P2s."""

    def test_idle_exit_vs_submit_race_never_loses_turn(self) -> None:
        # Drive idle exit and submit_turn into the same decision boundary under _cond: each
        # submission either gets 202 and completes, or gets 503. Never queued -> DAEMON_SHUTDOWN.
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"], idle_ttl_sec=0.05)
        daemon.start()
        token = daemon.token
        outcome: list[str] = []
        for _ in range(40):
            turn_id = str(uuid.uuid4())
            code, _ = self.request(daemon, "POST", "/turns", self.payload(turn_id), token=token)
            if code == 202:
                final = self.wait_turn(daemon, token, turn_id, timeout=5)
                self.assertNotEqual(final["error"], "DAEMON_SHUTDOWN", f"accepted turn lost: {final}")
                outcome.append(final["status"])
                if daemon.wait(timeout=0):
                    break
            else:
                outcome.append(f"HTTP{code}")
                self.assertEqual(code, 503, outcome)
                if daemon.wait(timeout=5):
                    break
        self.assertTrue(daemon.wait(timeout=8), "daemon should eventually exit after idle TTL")
        self.assertNotIn("DAEMON_SHUTDOWN", outcome)

    def test_idle_flip_is_atomic_with_submit_under_cond(self) -> None:
        # Direct invariant test: once idle shutdown flips _stopping under _cond, submit_turn -> 503;
        # if submit acquires _cond first, the turn is queued and is never failed with DAEMON_SHUTDOWN.
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        daemon._started = daemon._published = True; daemon.token = "t" * 64
        daemon._idle_anchor = time.monotonic() - 5.0
        with daemon._cond:
            daemon._stopping = True; daemon._shutdown_reason = "IDLE_TTL"
            with self.assertRaises(cd.DaemonError) as ctx:
                daemon.submit_turn(self.payload(str(uuid.uuid4())))
            self.assertEqual(ctx.exception.status, 503)

    def test_cancel_while_queued_wins_race_runner_never_called(self) -> None:
        calls: list[str] = []

        def runner(argv, **options):
            calls.append(argv[0]); return subprocess.Popen(argv, **options)

        daemon = self.new_daemon(cmd=[sys.executable, "-c", "import time; time.sleep(0.4)"], runner=runner)
        # Do not start the HTTP/dispatcher threads: submit+cancel while queued is the pre-spawn window.
        daemon._started = True; daemon._published = True; daemon._idle_anchor = time.monotonic()
        try:
            with daemon._cond:
                turn_id = str(uuid.uuid4())
                accepted = daemon.submit_turn(self.payload(turn_id, timeout_sec=10))
                self.assertEqual(accepted["status"], "queued")
                cancelled = daemon.cancel_turn(turn_id)
                self.assertEqual((cancelled["status"], cancelled["error"]), ("cancelled", "CANCELLED"))
                self.assertNotIn(turn_id, daemon._workers)
                self.assertNotIn("session-a", daemon._active_by_session)
                self.assertEqual(calls, [], "runner must not be called when cancel wins in queued state")
                self.assertEqual(daemon.get_turn(turn_id)["status"], "cancelled")
        finally:
            with daemon._cond:
                daemon._stopping = True

    def test_cancel_while_starting_never_spawns(self) -> None:
        class FakeStdin:
            def write(self, data):
                return len(data)
            def close(self):
                return None

        class FakeProcess:
            pid = 0
            returncode = 0
            stdin = FakeStdin()

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"], runner=lambda argv, **options: FakeProcess())
        daemon._started = daemon._published = True; daemon._idle_anchor = time.monotonic()
        turn_id = str(uuid.uuid4())
        turn = cd.Turn(turn_id=turn_id, session_id="s-start", workspace=os.getcwd(), model="m", provider="p",
                       reasoning_effort="low", prompt="x", timeout_sec=10, sandbox_mode="read-only")
        turn.status = "starting"; turn.deadline = time.monotonic() + 10
        with daemon._cond:
            daemon._turns[turn_id] = turn; daemon._active_by_session["s-start"] = turn_id
            result = daemon.cancel_turn(turn_id)
            # Cancel only requests cancellation; the worker owns cleanup and settlement.
            self.assertEqual(result["status"], "cancelling")
            self.assertTrue(turn.cancel_requested)
            self.assertEqual(daemon._active_by_session["s-start"], turn_id)
            self.assertEqual(daemon.get_turn(turn_id)["status"], "cancelling")
        daemon._worker_main(turn)
        self.assertEqual((turn.status, turn.error), ("cancelled", "CANCELLED"))
        self.assertNotIn("s-start", daemon._active_by_session)

    def test_cancel_while_running_marks_cancelling_then_cancelled_after_exit(self) -> None:
        holders: list[subprocess.Popen] = []

        def runner(argv, **options):
            process = subprocess.Popen(argv, **options); holders.append(process); return process

        daemon = self.new_daemon(cmd=[sys.executable, "-c", "import time; time.sleep(30)"], runner=runner)
        daemon.start()
        token = daemon.token
        turn_id = str(uuid.uuid4())
        self.assertEqual(self.request(daemon, "POST", "/turns", self.payload(turn_id, timeout_sec=30), token=token)[0], 202)
        for _ in range(200):
            if holders: break
            time.sleep(0.01)
        code, body = self.request(daemon, "POST", f"/turns/{turn_id}/cancel", token=token)
        self.assertEqual(code, 200, body)
        self.assertIn(body["status"], ("cancelling", "cancelled"))
        final = self.wait_turn(daemon, token, turn_id)
        self.assertEqual((final["status"], final["error"]), ("cancelled", "CANCELLED"))
        self.assertTrue(final["cleanup_error"] is None, final)

    def test_expired_deadline_skips_communicate_and_times_out(self) -> None:
        recorded: list[float | None] = []

        class FakeProcess:
            pid = 0
            returncode = None
            args = ["codex"]

            def communicate(self, input=None, timeout=None):
                recorded.append(timeout); return (b"", b"")

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"], runner=lambda argv, **options: FakeProcess())
        daemon.start()
        turn = cd.Turn(turn_id=str(uuid.uuid4()), session_id="s", workspace=os.getcwd(), model="m", provider="p",
                       reasoning_effort="low", prompt="x", timeout_sec=2.0, sandbox_mode="read-only")
        turn.status, turn.deadline = "running", time.monotonic() - 1.0
        daemon._worker_main(turn)
        self.assertEqual((turn.status, turn.error), ("failed", "TURN_TIMEOUT"))
        self.assertEqual(recorded, [], "expired deadline must not call communicate")

    def test_startup_recovery_preserves_concurrent_completed_write(self) -> None:
        state_path = self.home / "commander-bridge.json"
        state_path.write_text(json.dumps({"version": 1, "last_turn": {
            "s-stale": {"turn_id": str(uuid.uuid4()), "status": "running", "worker_pid": 999999},
            "s-live": {"turn_id": str(uuid.uuid4()), "status": "running"},
        }, "aliases": {"a": "b"}, "default_session_id": "s-1"}), encoding="utf-8")
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        # A concurrent writer (the bridge) commits completed for s-live before recovery reads.
        data = json.loads(state_path.read_text(encoding="utf-8"))
        data["last_turn"]["s-live"] = {"turn_id": data["last_turn"]["s-live"]["turn_id"], "status": "completed", "result": "ok"}
        state_path.write_text(json.dumps(data), encoding="utf-8")
        daemon._recover_stale_turns()
        recovered = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(recovered["last_turn"]["s-live"]["status"], "completed")
        self.assertEqual(recovered["last_turn"]["s-live"]["result"], "ok")
        self.assertEqual(recovered["aliases"], {"a": "b"})
        self.assertEqual(recovered["default_session_id"], "s-1")
        self.assertEqual(recovered["last_turn"]["s-stale"]["status"], "failed")
        self.assertEqual(recovered["last_turn"]["s-stale"]["error"], "DAEMON_RESTARTED_TURN_ABORTED")

    def test_startup_recovery_waits_on_shared_bridge_state_lock(self) -> None:
        state_path = self.home / "commander-bridge.json"
        record = {"turn_id": str(uuid.uuid4()), "status": "running"}
        state_path.write_text(json.dumps({"version": 1, "last_turn": {"s-1": record}}), encoding="utf-8")
        holder = cd.DaemonLock(self.home / "commander-bridge.lock")
        self.assertTrue(holder.acquire())
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        done = threading.Event()

        def recover() -> None:
            daemon._recover_stale_turns(); done.set()

        threading.Thread(target=recover, daemon=True).start()
        time.sleep(0.15)
        self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["last_turn"]["s-1"]["status"], "running")
        holder.release()
        self.assertTrue(done.wait(8.0))
        self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["last_turn"]["s-1"]["status"], "failed")

    def test_sensitive_values_in_url_and_session_never_reach_logs_including_rotated(self) -> None:
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"], idle_ttl_sec=0, log_max_bytes=2048)
        daemon.start()
        token = daemon.token
        secret_path = "SECRET_URL_VALUE_should_not_log"
        secret_session = "SECRET_SESSION_should_not_log"
        self.request(daemon, "GET", f"/unknown/{secret_path}", token=None)
        self.request(daemon, "GET", f"/unknown/{secret_path}", token=token)
        turn_id = str(uuid.uuid4())
        code, _ = self.request(daemon, "POST", "/turns", self.payload(turn_id, session_id=secret_session), token=token)
        self.assertEqual(code, 202)
        self.assertEqual(self.wait_turn(daemon, token, turn_id)["status"], "completed")
        # Adversarial direct writes with raw URL/session/token/prompt must be filtered by fixed fields.
        for index in range(120):
            daemon._log.write("daemon_event", route=f"/leak/{secret_path}", turn_id=turn_id, status="running",
                              error=secret_session, count=index, session_id=secret_session, token=token, prompt="PROMPT_SENTINEL")
        self.assertTrue((self.home / "codex-daemon.log.1").exists())
        for path in sorted(self.home.glob("codex-daemon.log*")):
            content = path.read_text(encoding="utf-8", errors="replace")
            for secret in (secret_path, secret_session, token, "PROMPT_SENTINEL"):
                with self.subTest(file=path.name, secret=secret[:12]):
                    self.assertNotIn(secret, content)
            for line in content.splitlines():
                self.assertLessEqual(len(line.encode("utf-8")), cd.MAX_LOG_LINE)

    def test_timeout_overflow_and_options_without_bearer(self) -> None:
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        daemon.start()
        token = daemon.token
        code, body = self.request(daemon, "POST", "/turns", self.payload(str(uuid.uuid4()), timeout_sec=10 ** 400), token=token)
        self.assertEqual(code, 400, body)
        code, _ = self.request(daemon, "OPTIONS", "/turns", token=None)
        self.assertIn(code, (401, 405))
        code, _ = self.request(daemon, "OPTIONS", "/turns", token=token)
        self.assertEqual(code, 405)

    def test_thread_start_failure_rolls_back_and_dispatcher_continues(self) -> None:
        import unittest.mock as mock
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        daemon.start()
        token = daemon.token
        first_id, second_id = str(uuid.uuid4()), str(uuid.uuid4())
        calls = {"n": 0}

        class FlakyThread(threading.Thread):
            def start(self) -> None:
                if self.name.startswith("codex-turn") and not getattr(self, "_exploded", False):
                    calls["n"] += 1
                    if calls["n"] == 1:
                        raise RuntimeError("can't start new thread")
                super().start()

        with mock.patch.object(cd.threading, "Thread", FlakyThread):
            code, _ = self.request(daemon, "POST", "/turns", self.payload(first_id, session_id="s-1"), token=token)
            self.assertEqual(code, 202)
            result = self.wait_turn(daemon, token, first_id, timeout=5)
            self.assertEqual((result["status"], result["error"]), ("failed", "THREAD_START_FAILED"))
            self.assertNotIn(first_id, daemon._workers)
            self.assertNotIn("s-1", daemon._active_by_session)
            code, _ = self.request(daemon, "POST", "/turns", self.payload(second_id, session_id="s-1"), token=token)
            self.assertEqual(code, 202)
            result2 = self.wait_turn(daemon, token, second_id, timeout=5)
            self.assertEqual(result2["status"], "completed")
            self.assertTrue(daemon._dispatcher_thread.is_alive())

    def test_lock_io_error_is_not_reported_as_already_running(self) -> None:
        import unittest.mock as mock
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        with mock.patch.object(cd.DaemonLock, "acquire", lambda self: False):
            daemon._lock.last_error, daemon._lock.contended = "PermissionError", False
            with self.assertRaises(cd.DaemonError) as ctx:
                daemon.start()
            self.assertNotIsInstance(ctx.exception, cd.AlreadyRunningError)
            self.assertEqual(ctx.exception.code, "DAEMON_LOCK_IO_ERROR")


class TestRework2Regressions(DaemonHarness):
    """Round-2 R2 rework: precise slot ownership, cleanup on comm errors, publish timing, URL safety."""

    def test_cancel_queued_middle_turn_keeps_same_session_serialization(self) -> None:
        events: list[tuple[str, str]] = []
        lock = threading.Lock()

        def runner(argv, **options):
            process = subprocess.Popen(argv, **options)
            with lock:
                events.append(("spawn", argv[-1]))
            return process

        script = "import sys,time; tag=sys.argv[1]; time.sleep(0.35); print('done', tag)"
        daemon = self.new_daemon(cmd=[sys.executable, "-c", script, "A"])
        daemon.start()
        # Use a runner that records which turn spawned, keyed by stdin content is not available; record
        # by process start order and assert C never starts before A finishes.
        token = daemon.token
        a, b, c = (str(uuid.uuid4()) for _ in range(3))
        self.assertEqual(self.request(daemon, "POST", "/turns", self.payload(a, session_id="s-shared", prompt="AAA"), token=token)[0], 202)
        self.assertEqual(self.request(daemon, "POST", "/turns", self.payload(b, session_id="s-shared", prompt="BBB"), token=token)[0], 202)
        self.assertEqual(self.request(daemon, "POST", "/turns", self.payload(c, session_id="s-shared", prompt="CCC"), token=token)[0], 202)
        # Wait until A is running, then cancel the middle queued turn B.
        self.wait_turn(daemon, token, a, statuses=("running",), timeout=5)
        code, body = self.request(daemon, "POST", f"/turns/{b}/cancel", token=token)
        self.assertEqual(code, 200, body)
        self.assertEqual(body["status"], "cancelled")
        ra = self.wait_turn(daemon, token, a, timeout=8)
        rc = self.wait_turn(daemon, token, c, timeout=8)
        rb = self.wait_turn(daemon, token, b, timeout=3)
        self.assertEqual(ra["status"], "completed")
        self.assertEqual(rb["status"], "cancelled")
        self.assertEqual(rc["status"], "completed")
        # C must start only after A finished (same session serialization preserved after B cancel).
        self.assertGreaterEqual(rc["started_at"], ra["finished_at"] - 0.001, f"C overlapped A: A={ra} C={rc}")
        self.assertEqual(daemon._active_by_session, {})

    def test_communicate_runtime_error_kills_and_reaps_before_slot_release(self) -> None:
        import unittest.mock as mock
        holders: list[subprocess.Popen] = []

        def runner(argv, **options):
            process = subprocess.Popen(argv, **options); holders.append(process); return process

        daemon = self.new_daemon(cmd=[sys.executable, "-c", "import time; time.sleep(30)"], runner=runner)
        daemon.start()
        token = daemon.token
        turn_id = str(uuid.uuid4())
        with mock.patch.object(cd.CodexDaemon, "_await_process", side_effect=RuntimeError("boom")):
            code, _ = self.request(daemon, "POST", "/turns", self.payload(turn_id, timeout_sec=30), token=token)
            self.assertEqual(code, 202)
            result = self.wait_turn(daemon, token, turn_id, timeout=8)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "INTERNAL_ERROR")
        self.assertTrue(result["cleanup_error"] is None, result)
        self.assertTrue(holders and holders[0].poll() is not None, "child must be terminated and reaped")
        self.assertEqual(daemon._active_by_session, {})
        self.assertNotIn(turn_id, daemon._workers)

    def test_stopping_returns_503_before_parsing_invalid_json(self) -> None:
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        daemon.start()
        with daemon._cond:
            daemon._stopping = True
        for attempt in range(5):
            with self.subTest(attempt=attempt):
                req = urllib.request.Request(f"http://127.0.0.1:{daemon.port}/turns", data=b"{not json",
                                             headers={"Authorization": f"Bearer {daemon.token}", "Content-Type": "application/json"}, method="POST")
                try:
                    urllib.request.urlopen(req, timeout=5)
                    self.fail("expected HTTPError")
                except urllib.error.HTTPError as error:
                    try:
                        self.assertEqual(error.code, 503)
                        body = json.loads(error.read().decode("utf-8"))
                        self.assertEqual(body["error"], "DAEMON_SHUTTING_DOWN")
                    finally:
                        error.close()

    def test_stopping_drains_65537_byte_body_before_503(self) -> None:
        import socket
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        daemon.start()
        with daemon._cond:
            daemon._stopping = True
        payload = b"x" * 65537
        head = (f"POST /turns HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {daemon.token}\r\n"
                "Content-Type: application/json\r\nContent-Length: 65537\r\nConnection: close\r\n\r\n").encode("ascii")
        with socket.create_connection(("127.0.0.1", daemon.port), timeout=5) as conn:
            conn.settimeout(5)
            conn.sendall(head + payload)
            response = b""
            while True:
                chunk = conn.recv(8192)
                if not chunk:
                    break
                response += chunk
        status_line, _, body = response.partition(b"\r\n\r\n")
        self.assertIn(b" 503 ", status_line.split(b"\r\n")[0], response[:200])
        self.assertEqual(json.loads(body.decode("utf-8"))["error"], "DAEMON_SHUTTING_DOWN")

    def test_handle_acquired_after_stop_or_cancel_is_cleaned_and_never_published_running(self) -> None:
        for reason in ("cancel", "stopping"):
            with self.subTest(reason=reason):
                holders: list[subprocess.Popen] = []

                def runner(argv, **options):
                    process = subprocess.Popen(argv, **options); holders.append(process); return process

                daemon = self.new_daemon(cmd=[sys.executable, "-c", "import time; time.sleep(30)"], runner=runner)
                daemon._started = True; daemon._published = True; daemon._idle_anchor = time.monotonic()
                turn_id = str(uuid.uuid4())
                turn = cd.Turn(turn_id=turn_id, session_id="s", workspace=os.getcwd(), model="m", provider="p",
                               reasoning_effort="low", prompt="x", timeout_sec=30, sandbox_mode="read-only")
                turn.status, turn.started_at = "starting", time.time(); turn.deadline = time.monotonic() + 30
                with daemon._cond:
                    daemon._turns[turn_id] = turn; daemon._active_by_session["s"] = turn_id
                    if reason == "cancel":
                        turn.cancel_requested = True
                    else:
                        daemon._stopping = True
                daemon._worker_main(turn)
                self.assertNotEqual(turn.status, "running", "must not publish running after stop/cancel")
                self.assertEqual(turn.status, "failed" if reason == "stopping" else "cancelled", turn)
                self.assertTrue(holders and holders[0].poll() is not None, "child must be terminated and reaped")
                self.assertEqual(daemon._active_by_session, {})

    def test_malformed_url_returns_400_without_leaking_path(self) -> None:
        import socket
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        daemon.start()
        secret = "SECRET_MALFORMED_URL_VALUE"
        raw = f"GET http://[::{secret}/health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode()
        with socket.create_connection(("127.0.0.1", daemon.port), timeout=5) as conn:
            conn.sendall(raw)
            response = b""
            while True:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                response += chunk
        text = response.decode("utf-8", errors="replace")
        self.assertIn("400", text.splitlines()[0])
        self.assertNotIn(secret, text)
        for path in self.home.glob("codex-daemon.log*"):
            self.assertNotIn(secret, path.read_text(encoding="utf-8", errors="replace"))

    def test_thread_start_failure_rolls_back_slot_only_for_owner(self) -> None:
        import unittest.mock as mock
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        daemon.start()
        token = daemon.token
        first_id, second_id = str(uuid.uuid4()), str(uuid.uuid4())
        calls = {"n": 0}

        class FlakyThread(threading.Thread):
            def start(self) -> None:
                if self.name.startswith("codex-turn"):
                    calls["n"] += 1
                    if calls["n"] == 1:
                        raise RuntimeError("can't start new thread")
                super().start()

        with mock.patch.object(cd.threading, "Thread", FlakyThread):
            self.assertEqual(self.request(daemon, "POST", "/turns", self.payload(first_id, session_id="s-1"), token=token)[0], 202)
            result = self.wait_turn(daemon, token, first_id, timeout=5)
            self.assertEqual((result["status"], result["error"]), ("failed", "THREAD_START_FAILED"))
            self.assertNotIn("s-1", daemon._active_by_session)
            self.assertEqual(self.request(daemon, "POST", "/turns", self.payload(second_id, session_id="s-1"), token=token)[0], 202)
            self.assertEqual(self.wait_turn(daemon, token, second_id, timeout=5)["status"], "completed")
            self.assertTrue(daemon._dispatcher_thread.is_alive())

    def test_communicate_timeout_respects_deadline_and_cleans(self) -> None:
        holders: list[subprocess.Popen] = []

        def runner(argv, **options):
            process = subprocess.Popen(argv, **options); holders.append(process); return process

        daemon = self.new_daemon(cmd=[sys.executable, "-c", "import time; time.sleep(30)"], runner=runner)
        daemon.start()
        token = daemon.token
        turn_id = str(uuid.uuid4())
        start = time.monotonic()
        self.assertEqual(self.request(daemon, "POST", "/turns", self.payload(turn_id, timeout_sec=0.3), token=token)[0], 202)
        result = self.wait_turn(daemon, token, turn_id, timeout=8)
        elapsed = time.monotonic() - start
        self.assertEqual((result["status"], result["error"]), ("failed", "TURN_TIMEOUT"))
        self.assertLess(elapsed, 6.0)
        self.assertTrue(holders and holders[0].poll() is not None)


class TestRework3Regressions(DaemonHarness):
    """Round-3 R2 rework: stdin failure settlement, sole worker cleanup owner, startup races."""

    def test_broken_pipe_with_zero_exit_marks_turn_failed_not_completed(self) -> None:
        class BrokenStdin:
            def __init__(self):
                self.closed = False

            def write(self, data):
                raise BrokenPipeError("child closed stdin")

            def close(self):
                self.closed = True

        class FakeProcess:
            pid = 0
            returncode = 0

            def __init__(self):
                self.stdin = BrokenStdin()

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"], runner=lambda argv, **options: FakeProcess())
        daemon.start()
        turn_id = str(uuid.uuid4())
        self.assertEqual(self.request(daemon, "POST", "/turns", self.payload(turn_id), token=daemon.token)[0], 202)
        result = self.wait_turn(daemon, daemon.token, turn_id)
        self.assertEqual((result["status"], result["error"]), ("failed", "STDIN_WRITE_FAILED"), result)
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(daemon._active_by_session, {})
        self.assertNotIn(turn_id, daemon._workers)

    def test_stdin_write_error_registered_immediately_before_close(self) -> None:
        registered = threading.Event()
        close_release = threading.Event()
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])

        class HangingCloseStdin:
            def write(self, data):
                raise BrokenPipeError("child closed stdin")

            def close(self):
                close_release.wait(5)

        stream = HangingCloseStdin()
        writer = threading.Thread(target=daemon._write_stdin, args=(stream, "PROMPT_SENTINEL"), name="codex-stdin", daemon=True)
        writer.start()
        try:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                with daemon._stdin_lock:
                    if id(stream) in daemon._stdin_errors:
                        registered.set()
                        break
                time.sleep(0.01)
            self.assertTrue(registered.is_set(), "write() error must be registered before close() finishes")
            self.assertEqual(daemon._stdin_errors.get(id(stream)), "BrokenPipeError")
            self.assertTrue(writer.is_alive(), "close() is still blocked; error was already recorded")
        finally:
            close_release.set()
            writer.join(timeout=3)

    def test_stuck_stdin_writer_with_zero_exit_is_failed_and_cleaned(self) -> None:
        import unittest.mock as mock
        release = threading.Event()
        terminate_calls: list[int] = []

        class StuckStdin:
            def write(self, data):
                release.wait(10)
                return len(data)

            def close(self):
                return None

        class FakeProcess:
            pid = 0
            returncode = 0

            def __init__(self):
                self.stdin = StuckStdin()

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"], runner=lambda argv, **options: FakeProcess())
        daemon.start()
        token = daemon.token
        turn_id = str(uuid.uuid4())
        real_terminate = cd.CodexDaemon._terminate_tree
        orig_join = cd.threading.Thread.join

        def spy_terminate(_daemon, process, pgid=None):
            terminate_calls.append(1)
            return real_terminate(_daemon, process, pgid)

        try:
            with mock.patch.object(cd.CodexDaemon, "_terminate_tree", spy_terminate), \
                    mock.patch.object(cd.threading.Thread, "join", lambda self, timeout=None: None if self.name == "codex-stdin" else orig_join(self, timeout=timeout)):
                self.assertEqual(self.request(daemon, "POST", "/turns", self.payload(turn_id), token=token)[0], 202)
                result = self.wait_turn(daemon, token, turn_id)
        finally:
            release.set()
        self.assertEqual((result["status"], result["error"]), ("failed", "STDIN_WRITE_FAILED"), result)
        self.assertEqual(result["returncode"], 0)
        self.assertTrue(terminate_calls, "stuck stdin writer must trigger process-tree cleanup")
        self.assertEqual(daemon._active_by_session, {})
        self.assertNotIn(turn_id, daemon._workers)

    def test_prompt_encoding_happens_inside_stdin_writer_thread(self) -> None:
        encode_threads: list[str] = []
        write_threads: list[str] = []

        class RecordingPrompt(str):
            def encode(self, *args, **kwargs):
                encode_threads.append(threading.current_thread().name)
                return super().encode(*args, **kwargs)

        class FakeStdin:
            def write(self, data):
                write_threads.append(threading.current_thread().name)
                return len(data)

            def close(self):
                return None

        class FakeProcess:
            pid = 0
            returncode = 0
            stdin = FakeStdin()

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"], runner=lambda argv, **options: FakeProcess())
        turn = cd.Turn(turn_id=str(uuid.uuid4()), session_id="s", workspace=os.getcwd(), model="m", provider="p",
                       reasoning_effort="low", prompt=RecordingPrompt("PROMPT_SENTINEL"), timeout_sec=10, sandbox_mode="read-only")
        turn.status, turn.deadline = "starting", time.monotonic() + 10
        daemon._worker_main(turn)
        self.assertEqual((turn.status, turn.error), ("completed", None))
        self.assertEqual(encode_threads, ["codex-stdin"])
        self.assertEqual(write_threads, ["codex-stdin"])

    def test_cancel_starting_waits_for_cleanup_and_taskkill_failure_is_failed(self) -> None:
        import unittest.mock as mock
        entered, allow_spawn = threading.Event(), threading.Event()
        cleanup_started, allow_cleanup = threading.Event(), threading.Event()
        spawns: list[int] = []

        class FakeStdin:
            def write(self, data):
                return len(data)
            def close(self):
                return None

        class FakeProcess:
            pid = 0
            returncode = 0
            stdin = FakeStdin()

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        def runner(argv, **options):
            spawns.append(len(spawns) + 1)
            if len(spawns) == 1:
                entered.set()
                allow_spawn.wait(5)
            return FakeProcess()

        def fake_terminate(_daemon, process, pgid=None):
            cleanup_started.set()
            allow_cleanup.wait(5)
            return "TASKKILL_FAILED"

        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"], runner=runner)
        daemon.start()
        token = daemon.token
        a, c = str(uuid.uuid4()), str(uuid.uuid4())
        try:
            with mock.patch.object(cd.CodexDaemon, "_terminate_tree", fake_terminate):
                self.assertEqual(self.request(daemon, "POST", "/turns", self.payload(a, session_id="s-shared"), token=token)[0], 202)
                self.assertTrue(entered.wait(5), "worker A should reach the runner")
                code, body = self.request(daemon, "POST", f"/turns/{a}/cancel", token=token)
                self.assertEqual(code, 200, body)
                self.assertEqual(body["status"], "cancelling")
                self.assertEqual(daemon.get_turn(a)["status"], "cancelling")
                self.assertIn(a, daemon._workers)
                self.assertEqual(daemon._active_by_session.get("s-shared"), a)
                self.assertEqual(self.request(daemon, "POST", "/turns", self.payload(c, session_id="s-shared"), token=token)[0], 202)
                allow_spawn.set()
                self.assertTrue(cleanup_started.wait(5), "worker A should enter cleanup")
                time.sleep(0.15)
                self.assertEqual(len(spawns), 1, "C must not spawn before A cleanup completes")
                self.assertEqual(daemon.get_turn(a)["status"], "cancelling")
                self.assertEqual(daemon._active_by_session.get("s-shared"), a)
                allow_cleanup.set()
                final_a = self.wait_turn(daemon, token, a)
                final_c = self.wait_turn(daemon, token, c)
        finally:
            allow_spawn.set(); allow_cleanup.set()
        self.assertEqual((final_a["status"], final_a["error"], final_a["cleanup_error"]), ("failed", "CANCELLED", "TASKKILL_FAILED"), final_a)
        self.assertEqual((final_c["status"], final_c["error"]), ("completed", None), final_c)
        self.assertGreaterEqual(final_c["started_at"], final_a["finished_at"] - 0.001, "C must start only after A settled")
        self.assertEqual(daemon._active_by_session, {})
        self.assertNotIn(a, daemon._workers)

    def test_recovery_os_stat_permission_error_records_recover_failed(self) -> None:
        import unittest.mock as mock
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        with mock.patch.object(cd.os, "stat", side_effect=PermissionError("denied")):
            daemon._recover_stale_turns()
        self.assertEqual(daemon._recovery_error, "STATE_UNREADABLE")
        log_text = daemon.log_path.read_text(encoding="utf-8")
        events = [json.loads(line) for line in log_text.splitlines()]
        self.assertTrue(any(e.get("event") == "recover_failed" and e.get("error") == "STATE_UNREADABLE" for e in events), events)

    def test_recovery_missing_state_is_skipped_without_recover_failed(self) -> None:
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        daemon._recover_stale_turns()
        self.assertIsNone(daemon._recovery_error)
        self.assertFalse(daemon.log_path.exists() and "recover_failed" in daemon.log_path.read_text(encoding="utf-8"))

    def test_stop_during_startup_recovery_never_binds_or_publishes_discovery(self) -> None:
        for mode in ("stop", "sigterm"):
            with self.subTest(mode=mode):
                daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
                real_recover = daemon._recover_stale_turns
                original_handler = None

                def recover_then_stop():
                    real_recover()
                    if mode == "stop":
                        daemon.stop("SIGTERM")
                    else:
                        # Simulate the signal handler: lock-free flag only, then the next start()
                        # checkpoint must observe it and abort before binding/publishing.
                        daemon._sigterm_received = True

                daemon._recover_stale_turns = recover_then_stop  # type: ignore[method-assign]
                try:
                    with self.assertRaises(cd.DaemonError) as ctx:
                        daemon.start()
                finally:
                    if mode == "sigterm":
                        daemon._sigterm_received = False
                self.assertEqual(ctx.exception.code, "DAEMON_SHUTTING_DOWN")
                self.assertTrue(daemon._stop_complete.wait(5), "shutdown must complete")
                self.assertIsNone(daemon._httpd)
                self.assertFalse(daemon._published)
                self.assertFalse(daemon._started)
                self.assertFalse((self.home / "codex-daemon.json").exists())
                self.assertIsNone(daemon._lock._handle, "instance lock must be released")

    def test_sigterm_handler_is_lock_free_and_log_free(self) -> None:
        daemon = self.new_daemon(cmd=[sys.executable, "-c", "pass"])
        source = (SERVER_DIR / "codex_daemon.py").read_text(encoding="utf-8")
        self.assertIn('setattr(daemon, "_sigterm_received", True)', source)
        self.assertNotIn("lambda *_: daemon.initiate_shutdown", source)
        self.assertNotIn("daemon._log.write", source.split("signal.signal(signal.SIGTERM")[1].split("except (ValueError, OSError)")[0])
        # Calling the lock-free flag from inside a held DaemonLog._lock must not deadlock.
        with daemon._log._lock:
            daemon._sigterm_received = True
            self.assertTrue(daemon._sigterm_received)
        daemon._sigterm_received = False


if __name__ == "__main__":
    unittest.main()
