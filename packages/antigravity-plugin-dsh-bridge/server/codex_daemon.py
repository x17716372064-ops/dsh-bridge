#!/usr/bin/env python3
"""Single-instance loopback Codex daemon (stdlib only).

Prompts go only to child stdin and are never logged or returned; the bearer token lives in the 0600
discovery file and is never printed. Windows children spawn with CREATE_NO_WINDOW only.
"""
from __future__ import annotations
import argparse, ctypes, errno, hmac, json, math, os, re, secrets, signal, stat, subprocess, sys, tempfile, threading, time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Sequence
from urllib.parse import urlsplit
if os.name == "nt":
    import msvcrt
else:
    import fcntl

DAEMON_VERSION = "0.4.8"
DEFAULT_IDLE_TTL_SEC = DEFAULT_TURN_TIMEOUT_SEC = 1800.0
LOG_MAX_BYTES, MAX_BODY_BYTES = 2 * 1024 * 1024, 8 * 1024 * 1024
MAX_LOG_LINE = 1024
READ_TIMEOUT_SEC = 10.0
STARTING_GRACE_SEC = 120.0
SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access")
TURN_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
WINDOWS_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
TURN_FIELDS = ("session_id", "workspace", "model", "provider", "reasoning_effort")
STATE_FILE_NAME, STATE_LOCK_NAME = "commander-bridge.json", "commander-bridge.lock"
LOG_FIELDS = ("route", "turn_id", "status", "count", "error")
ROUTES = frozenset({"health", "turn_submit", "turn_get", "turn_cancel", "shutdown", "other"})
SAFE_ERROR = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
ACTIVE_STATES = frozenset({"starting", "running", "cancelling"})
TERMINAL_STATES = frozenset({"completed", "failed", "cancelled"})


class DaemonError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message); self.code, self.message, self.status = code, message, status

    def payload(self) -> dict[str, Any]:
        return {"ok": False, "error": self.code, "message": self.message}


class AlreadyRunningError(DaemonError):
    def __init__(self, message: str, error_type: str = "") -> None:
        super().__init__("DAEMON_ALREADY_RUNNING", message, 409); self.error_type = error_type


class LockBusyError(OSError):
    """The lock file is held by another process (contention, not an I/O failure)."""


def _is_turn_id(value: Any) -> bool:
    return isinstance(value, str) and bool(TURN_ID_RE.fullmatch(value))


def _resolve_home(home: str | os.PathLike[str] | None) -> Path:
    if home is None:
        home = os.environ.get("DSH_BRIDGE_CODEX_HOME", "").strip() or str(Path.home() / ".codex")
    return Path(os.path.normpath(os.path.abspath(os.path.expanduser(os.fspath(home)))))


def _write_json(path: Path, payload: dict[str, Any], mode: int | None = None) -> None:
    """Same-directory temp + fsync + os.replace; optional chmod 0600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)); temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2); handle.write("\n"); handle.flush(); os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(temp, mode)
        for attempt in range(10):
            try:
                os.replace(temp, path); break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.01)
        if mode is not None:
            os.chmod(path, mode)
    except BaseException:
        try:
            temp.unlink(missing_ok=True)
        except OSError as exc:
            sys.stderr.write(f"codex-daemon temp cleanup failed: {type(exc).__name__}\n")
        raise


class DaemonLock:
    """Exclusive file lock. `contended` distinguishes a held lock from real I/O errors."""
    def __init__(self, path: Path, timeout: float = 0.0) -> None:
        self.path, self._handle, self.last_error = path, None, ""
        self.timeout, self.contended = max(0.0, float(timeout)), False

    def acquire(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True); handle = open(self.path, "a+b")
        except OSError as exc:
            self.last_error = type(exc).__name__; self.contended = False
            return False
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0"); handle.flush()
            deadline = time.monotonic() + self.timeout
            while True:
                try:
                    handle.seek(0)
                    if os.name == "nt":
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._handle = handle; self.contended = False
                    return True
                except OSError as exc:
                    if self.timeout and time.monotonic() < deadline:
                        time.sleep(0.01); continue
                    self.last_error = type(exc).__name__
                    if os.name == "nt":
                        self.contended = exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)
                    else:
                        # POSIX flock contention is exactly EAGAIN/EWOULDBLOCK; EACCES is I/O/perms.
                        self.contended = exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK)
                    handle.close(); return False
        except OSError as exc:
            self.last_error = type(exc).__name__; self.contended = False
            try:
                handle.close()
            except OSError as close_exc:
                sys.stderr.write(f"codex-daemon lock close failed: {type(close_exc).__name__}\n")
            return False

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError as exc:
            sys.stderr.write(f"codex-daemon lock release failed: {type(exc).__name__}\n")
        finally:
            handle.close()


class DaemonLog:
    """JSON-lines log accepting only fixed safe fields; per-file cap with one rotated backup."""
    def __init__(self, path: Path, max_bytes: int | None = None, max_line: int | None = None) -> None:
        self.path, self.max_bytes = path, (LOG_MAX_BYTES if max_bytes is None else max(256, int(max_bytes)))
        self.max_line, self._lock = (MAX_LOG_LINE if max_line is None else max(64, int(max_line))), threading.Lock()

    def write(self, event: str, **fields: Any) -> None:
        record: dict[str, Any] = {"ts": round(time.time(), 3), "event": event if event in ("started", "start_failed", "already_running", "daemon_error", "shutdown_requested", "stopped", "idle_ttl_expired", "turn_queued", "turn_started", "turn_finished", "turn_timeout", "turn_cancelled", "spawn_failed", "communicate_failed", "turn_internal_error", "request_error", "response_error", "auth_rejected", "recover_turns", "recover_failed") else "daemon_event"}
        for key in LOG_FIELDS:
            if key not in fields or fields[key] is None:
                continue
            value = fields[key]
            if key == "route":
                record[key] = value if value in ROUTES else "other"
            elif key == "turn_id":
                if _is_turn_id(value):
                    record[key] = value
            elif key == "status":
                record[key] = value if isinstance(value, str) and value in (ACTIVE_STATES | TERMINAL_STATES | {"queued", "cancelling"}) else "unknown"
            elif key == "count":
                if isinstance(value, int) and not isinstance(value, bool):
                    record[key] = value
            elif key == "error":
                record[key] = value if isinstance(value, str) and SAFE_ERROR.fullmatch(value) else "UNKNOWN"
        line = (json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
        if len(line) > self.max_line:
            line = line[: self.max_line - 1] + b"\n"
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.path.exists() and self.path.stat().st_size + len(line) > self.max_bytes:
                    os.replace(self.path, self.path.with_name(self.path.name + ".1"))
                with open(self.path, "ab") as handle:
                    handle.write(line)
            except OSError as exc:
                sys.stderr.write(f"codex-daemon log write failed: {type(exc).__name__}\n")


class Turn:
    """In-memory turn record; prompt is cleared on settlement and never exposed publicly."""
    def __init__(self, **kw: Any) -> None:
        self.status, self.started_at, self.finished_at, self.returncode, self.error = "queued", None, None, None, None
        self.deadline: float | None = None; self.process: Any = None; self.pgid: int | None = None
        self.created_at = time.time(); self.cancel_requested = False; self.cleanup_error: str | None = None
        self.prompt: str = kw.pop("prompt"); self.__dict__.update(kw)

    def __repr__(self) -> str:
        return f"Turn(turn_id={self.turn_id!r}, status={self.status!r})"


def _pid_alive(pid: Any) -> bool:
    """Conservative liveness probe: unknown/permission failures count as alive."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        if os.name == "nt":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return ctypes.get_last_error() == 5
            try:
                code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == 259
                return True
            finally:
                kernel32.CloseHandle(handle)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError as exc:
            return exc.errno != errno.ESRCH
        if sys.platform.startswith("linux"):
            try:
                stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
                closing = stat.rfind(")")
                if closing >= 0 and stat[closing + 2:closing + 3] == "Z":
                    return False
            except OSError:
                return True
        return True
    except Exception:
        return True


class CodexDaemon:
    """Loopback HTTP daemon: per-session FIFO queues, strict turn states, watchdog, idle exit."""
    def __init__(self, codex_home: str | os.PathLike[str] | None = None, *, port: int = 0, idle_ttl_sec: float = DEFAULT_IDLE_TTL_SEC,
                 timeout_sec: float = DEFAULT_TURN_TIMEOUT_SEC, poll_interval_sec: float = 0.05, log_max_bytes: int | None = None,
                 cmd: Sequence[str] | None = None, runner: Callable[..., Any] | None = None) -> None:
        self.home = _resolve_home(codex_home)
        self.lock_path, self.discovery_path = self.home / "codex-daemon.lock", self.home / "codex-daemon.json"
        self.log_path, self.state_path = self.home / "codex-daemon.log", self.home / STATE_FILE_NAME
        self.state_lock_path = self.home / STATE_LOCK_NAME
        self.port, self._idle_ttl_sec, self._default_timeout_sec = int(port), float(idle_ttl_sec), float(timeout_sec)
        if not math.isfinite(self._default_timeout_sec) or self._default_timeout_sec <= 0 or not math.isfinite(self._idle_ttl_sec):
            raise ValueError("timeout_sec must be positive finite and idle_ttl_sec finite")
        self._poll_interval, self._log_max_bytes, self._runner = max(0.005, float(poll_interval_sec)), log_max_bytes, runner
        self._cmd = list(cmd) if cmd is not None else None
        if self._cmd is not None and not self._cmd:
            raise ValueError("cmd must not be empty")
        self.token: str | None = None; self._log, self._lock = DaemonLog(self.log_path, log_max_bytes), DaemonLock(self.lock_path)
        self._cond, self._turns, self._pending = threading.Condition(threading.RLock()), {}, deque()
        self._active_by_session: dict[str, str] = {}; self._workers: dict[str, threading.Thread] = {}
        self._stopping, self._started, self._published, self._recovery_error = False, False, False, None
        self._shutdown_reason: str | None = None
        self._started_wall = self._started_mono = 0.0; self._idle_anchor: float | None = None
        self._httpd: Any = None; self._http_thread = self._dispatcher_thread = self._supervisor_thread = None
        self._stop_lock, self._stop_started, self._stop_complete = threading.Lock(), False, threading.Event()
        self._last_stdin_error: str | None = None
        self._stdin_errors: dict[int, str] = {}
        self._stdin_lock = threading.Lock()
        self._sigterm_received = False  # lock-free flag set by the SIGTERM handler only

    # ----- lifecycle -------------------------------------------------------
    def _honor_sigterm(self) -> None:
        """Act on the lock-free SIGTERM flag from a normal thread, never from the signal handler."""
        if not self._sigterm_received:
            return
        with self._cond:
            already_stopping = self._stopping
        if not already_stopping:
            self.initiate_shutdown("SIGTERM")

    def _raise_if_stopping(self) -> None:
        self._honor_sigterm()
        with self._cond:
            if self._stopping or self._sigterm_received:
                raise DaemonError("DAEMON_SHUTTING_DOWN", "Daemon is shutting down.", 503)

    def start(self) -> dict[str, Any]:
        with self._cond:
            if self._started:
                raise RuntimeError("Daemon instance already started.")
            if self._stopping:
                raise DaemonError("DAEMON_SHUTTING_DOWN", "Daemon is shutting down.", 503)
        self.home.mkdir(parents=True, exist_ok=True)
        self._log, self._lock = DaemonLog(self.log_path, self._log_max_bytes), DaemonLock(self.lock_path)
        if not self._lock.acquire():
            self._log.write("already_running", error="LOCK_CONTENDED" if self._lock.contended else "LOCK_IO_ERROR")
            if self._lock.contended:
                raise AlreadyRunningError("Another codex daemon holds the instance lock.", self._lock.last_error)
            raise DaemonError("DAEMON_LOCK_IO_ERROR", f"Unable to acquire the instance lock ({self._lock.last_error or 'OSError'}).", 500)
        try:
            self._raise_if_stopping()  # before recovery
            self._recover_stale_turns()
            self._raise_if_stopping()  # after recovery
            # Bind, start threads and publish discovery under _cond so stop()/SIGTERM can never
            # complete between a checkpoint and publishing the listener/discovery.
            with self._cond:
                self._raise_if_stopping()  # before binding the listener
                self.token = secrets.token_hex(32)
                self._httpd = ThreadingHTTPServer(("127.0.0.1", self.port), CodexRequestHandler)
                self._httpd.daemon, self._httpd.daemon_threads = self, True  # type: ignore[attr-defined]
                self.port = int(self._httpd.server_address[1]); self._started_wall, self._started_mono = time.time(), time.monotonic()
                self._http_thread = threading.Thread(target=self._httpd.serve_forever, name="codex-daemon-http", daemon=True)
                self._dispatcher_thread = threading.Thread(target=self._dispatch_loop, name="codex-daemon-dispatch", daemon=True)
                self._supervisor_thread = threading.Thread(target=self._supervisor_loop, name="codex-daemon-supervisor", daemon=True)
                for thread in (self._http_thread, self._dispatcher_thread, self._supervisor_thread):
                    thread.start()
                self._raise_if_stopping()  # before writing the discovery file
                _write_json(self.discovery_path, self._discovery(), mode=0o600)
                self._raise_if_stopping()  # after writing the discovery file
                self._started = True; self._published = True
                self._idle_anchor = time.monotonic()  # idle timing starts only after discovery is published
                self._cond.notify_all()
            self._log.write("started", count=1)
        except BaseException as exc:
            self._log.write("start_failed", error="START_ABORTED"); self._abort_start(); raise
        return self._discovery()

    def _discovery(self) -> dict[str, Any]:
        return {"host": "127.0.0.1", "port": self.port, "pid": os.getpid(), "started_at": self._started_wall, "daemon_version": DAEMON_VERSION, "token": self.token}

    def _remove_discovery(self) -> None:
        try:
            raw = json.loads(self.discovery_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self._log.write("daemon_error", error="DISCOVERY_ALREADY_GONE")
            return
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            self._log.write("daemon_error", error="DISCOVERY_CLEANUP_READ_FAILED"); return
        if isinstance(raw, dict) and raw.get("pid") == os.getpid() and raw.get("token") == self.token:
            try:
                self.discovery_path.unlink(missing_ok=True)
            except OSError as exc:
                self._log.write("daemon_error", error="DISCOVERY_CLEANUP_FAILED")

    def _stop_http(self, timeout: float = 3.0) -> None:
        httpd, thread = self._httpd, self._http_thread
        if httpd is None:
            return
        try:
            if thread is not None and thread.is_alive():
                httpd.shutdown(); thread.join(timeout=timeout)
        except Exception as exc:
            self._log.write("daemon_error", error="HTTP_SHUTDOWN_FAILED")
        try:
            httpd.server_close()
        except OSError as exc:
            self._log.write("daemon_error", error="HTTP_CLOSE_FAILED")

    @staticmethod
    def _join(threads: Sequence[Any], timeout: float) -> None:
        current = threading.current_thread()
        for thread in threads:
            if thread is not None and thread.is_alive() and thread is not current:
                thread.join(timeout=timeout)

    def _abort_start(self) -> None:
        # Route aborts through the single stop path; if a stop is already in flight (e.g. SIGTERM
        # handling) this waits for it so cleanup finishes before start() reports failure.
        self.stop("START_ABORTED")

    def initiate_shutdown(self, reason: str = "SHUTDOWN") -> dict[str, Any]:
        with self._cond:
            self._stopping = True; self._shutdown_reason = self._shutdown_reason or reason; self._cond.notify_all()
        self._log.write("shutdown_requested", count=1)
        threading.Thread(target=self.stop, args=(reason,), name="codex-daemon-stop", daemon=True).start()
        return {"ok": True, "status": "shutting_down", "reason": reason}

    def stop(self, reason: str | None = None) -> None:
        with self._stop_lock:
            waiter, self._stop_started = self._stop_started, True
        if waiter:
            self._stop_complete.wait(timeout=15.0); return
        try:
            self._do_stop(reason)
        finally:
            self._stop_complete.set()

    def _do_stop(self, reason: str | None) -> None:
        with self._cond:
            if not self._stopping:
                self._stopping = True; self._shutdown_reason = reason or "SHUTDOWN"
            self._cond.notify_all()
        self._stop_http(5.0)
        now_wall = time.time()
        with self._cond:
            for turn in self._turns.values():
                if turn.status == "queued":
                    turn.status, turn.error, turn.finished_at, turn.prompt = "failed", "DAEMON_SHUTDOWN", now_wall, ""
                    self._cleanup_slot(turn)
                elif turn.status in ("starting", "running", "cancelling") and turn.turn_id not in self._workers:
                    # Active turns with a worker are settled only by that worker after cleanup.
                    turn.status, turn.error = ("cancelled", "CANCELLED") if turn.cancel_requested else ("failed", "DAEMON_SHUTDOWN")
                    turn.finished_at = now_wall
                    self._cleanup_slot(turn)
            self._pending.clear(); workers = list(self._workers.values()); self._cond.notify_all()
        self._join([*workers, self._dispatcher_thread, self._supervisor_thread], 5.0)
        self._remove_discovery(); self._lock.release(); self._log.write("stopped", count=1); self._started = False

    def wait(self, timeout: float | None = None) -> bool:
        return self._stop_complete.wait(timeout)

    # ----- startup recovery (shares commander-bridge.lock with the bridge) --
    def _recover_stale_turns(self) -> None:
        try:
            st = os.stat(self.state_path)
        except FileNotFoundError as exc:
            self._recovery_error = None  # no state file yet: normal first start
            return
        except OSError:
            self._recovery_error = "STATE_UNREADABLE"; self._log.write("recover_failed", error="STATE_UNREADABLE"); return
        if not stat.S_ISREG(st.st_mode):
            return
        try:
            self.state_lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock = DaemonLock(self.state_lock_path, timeout=5.0)
            acquired = lock.acquire()
        except OSError as exc:
            self._recovery_error = "STATE_LOCK_IO_ERROR"; self._log.write("recover_failed", error="STATE_LOCK_IO_ERROR"); return
        if not acquired:
            reason = "STATE_LOCK_CONTENDED" if lock.contended else "STATE_LOCK_IO_ERROR"
            self._recovery_error = reason; self._log.write("recover_failed", error=reason); return
        try:
            try:
                raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                self._recovery_error = "STATE_UNREADABLE"; self._log.write("recover_failed", error="STATE_UNREADABLE"); return
            if not isinstance(raw, dict) or not isinstance(raw.get("last_turn"), dict):
                self._recovery_error = "STATE_INVALID"; self._log.write("recover_failed", error="STATE_INVALID"); return
            now_ms, recovered, skipped = int(time.time() * 1000), 0, 0
            for record in raw["last_turn"].values():
                if not isinstance(record, dict) or record.get("status") not in ACTIVE_STATES:
                    continue
                if any(_pid_alive(record.get(key)) for key in ("codex_pid", "worker_pid")):
                    continue
                # A `starting` record without worker/codex pid may belong to a live bridge that is
                # spawning right now: only reclaim it after the grace period.
                if record.get("status") == "starting" and not any(record.get(key) for key in ("codex_pid", "worker_pid")):
                    started_ms = record.get("started_at")
                    if not isinstance(started_ms, int) or isinstance(started_ms, bool) or started_ms < 1_000_000_000_000 or now_ms - started_ms < int(STARTING_GRACE_SEC * 1000):
                        skipped += 1; continue
                record.update(status="failed", error="DAEMON_RESTARTED_TURN_ABORTED", finished_at=now_ms); recovered += 1
            if not recovered:
                self._recovery_error = None; return
            try:
                _write_json(self.state_path, raw)
            except OSError as exc:
                self._recovery_error = "STATE_WRITE_FAILED"; self._log.write("recover_failed", error="STATE_WRITE_FAILED"); return
            self._recovery_error = None; self._log.write("recover_turns", count=recovered)
        finally:
            lock.release()

    # ----- validation and public views -------------------------------------
    def authorized(self, header: str | None) -> bool:
        token = self.token
        return bool(token and isinstance(header, str) and header.startswith("Bearer ") and hmac.compare_digest(header[7:].encode("utf-8"), token.encode("utf-8")))

    def health(self) -> dict[str, Any]:
        with self._cond:
            running = sum(1 for t in self._turns.values() if t.status in ("running", "cancelling"))
            queued = sum(1 for t in self._turns.values() if t.status in ("queued", "starting"))
            uptime = max(0.0, time.monotonic() - self._started_mono)
        return {"ok": True, "pid": os.getpid(), "daemon_version": DAEMON_VERSION, "uptime_sec": round(uptime, 3), "active_turns": running, "queued_turns": queued}

    def _validate_turn(self, data: Any) -> Turn:
        if not isinstance(data, dict) or not _is_turn_id(data.get("turn_id")):
            raise DaemonError("INVALID_REQUEST", "turn_id must be a canonical lowercase UUID.")
        values: dict[str, str] = {}
        for name in TURN_FIELDS:
            value = data.get(name)
            if not isinstance(value, str) or not value.strip():
                raise DaemonError("INVALID_REQUEST", f"{name} must be a non-empty string.")
            values[name] = value.strip()
        prompt = data.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise DaemonError("INVALID_REQUEST", "prompt must be a non-empty string.")
        sandbox_mode = data.get("sandbox_mode", "read-only")
        if not isinstance(sandbox_mode, str) or sandbox_mode not in SANDBOX_MODES:
            raise DaemonError("INVALID_REQUEST", "sandbox_mode is not supported.")
        raw_timeout = data.get("timeout_sec", self._default_timeout_sec)
        try:
            if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
                raise OverflowError("not numeric")
            timeout = float(raw_timeout)
        except (OverflowError, ValueError, TypeError):
            raise DaemonError("INVALID_REQUEST", "timeout_sec must be a positive finite number.") from None
        if not math.isfinite(timeout) or timeout <= 0:
            raise DaemonError("INVALID_REQUEST", "timeout_sec must be a positive finite number.")
        return Turn(turn_id=data["turn_id"], sandbox_mode=sandbox_mode, prompt=prompt, timeout_sec=timeout, **values)

    def _public(self, turn: Turn) -> dict[str, Any]:
        keys = ("turn_id", "session_id", "status", "model", "provider", "reasoning_effort", "sandbox_mode",
                "timeout_sec", "created_at", "started_at", "finished_at", "returncode", "error", "cleanup_error")
        return {"ok": True, **{k: getattr(turn, k) for k in keys}}

    def ensure_accepting(self) -> None:
        with self._cond:
            if self._stopping or not self._published:
                raise DaemonError("DAEMON_SHUTTING_DOWN", "Daemon is shutting down.", 503)

    def submit_turn(self, data: Any) -> dict[str, Any]:
        self.ensure_accepting()
        turn = self._validate_turn(data)
        with self._cond:
            if self._stopping or not self._published:
                raise DaemonError("DAEMON_SHUTTING_DOWN", "Daemon is shutting down.", 503)
            existing = self._turns.get(turn.turn_id)
            if existing is not None:
                return {"ok": True, "turn_id": existing.turn_id, "status": existing.status}
            self._turns[turn.turn_id] = turn; self._pending.append(turn); self._idle_anchor = None; self._cond.notify_all()
            result = {"ok": True, "turn_id": turn.turn_id, "status": turn.status}
        self._log.write("turn_queued", turn_id=turn.turn_id, status="queued"); return result

    def _get(self, turn_id: str) -> Turn:
        if not _is_turn_id(turn_id):
            raise DaemonError("INVALID_REQUEST", "turn_id must be a canonical lowercase UUID.")
        turn = self._turns.get(turn_id)
        if turn is None:
            raise DaemonError("TURN_NOT_FOUND", "Unknown turn_id.", 404)
        return turn

    def get_turn(self, turn_id: str) -> dict[str, Any]:
        with self._cond:
            return self._public(self._get(turn_id))

    def cancel_turn(self, turn_id: str) -> dict[str, Any]:
        with self._cond:
            turn = self._get(turn_id)
            if turn.status in TERMINAL_STATES or turn.status == "cancelling":
                return self._public(turn)
            turn.cancel_requested = True
            if turn.status == "queued":
                # No worker exists for a queued turn: remove it and settle here.
                try:
                    self._pending.remove(turn)
                except ValueError as exc:
                    self._log.write("daemon_error", error="CANCEL_QUEUE_INCONSISTENT")
                turn.status, turn.error, turn.finished_at, turn.prompt = "cancelled", "CANCELLED", time.time(), ""
                # Value-matched release: a queued turn holds no session slot, so this is a no-op
                # for the session owner and never breaks same-session serialization.
                self._cleanup_slot(turn); result = self._public(turn)
            else:
                # starting / running: request cancellation only. The worker is the sole owner
                # that terminates/reaps the child, publishes the terminal state and frees the slot.
                turn.status = "cancelling"
                result = self._public(turn)
            self._cond.notify_all()
        self._log.write("turn_cancelled", turn_id=turn_id, status=result["status"]); return result

    # ----- execution -------------------------------------------------------
    def _argv(self, turn: Turn) -> list[str]:
        return list(self._cmd) if self._cmd is not None else ["codex", "exec", "--sandbox", turn.sandbox_mode, "-C", turn.workspace,
            "-m", turn.model, "-c", f'model_provider="{turn.provider}"', "-c", f'model_reasoning_effort="{turn.reasoning_effort}"', "--json", "-"]

    def _cleanup_slot(self, turn: Turn) -> None:
        """Called with _cond held after a turn reaches a terminal state.

        Only the turn that truly owns the session slot may release it (value-matched by turn_id):
        cancelling a queued turn B must never clear session A's in-flight occupation.
        """
        turn.prompt = ""
        if self._active_by_session.get(turn.session_id) == turn.turn_id:
            del self._active_by_session[turn.session_id]
        self._workers.pop(turn.turn_id, None)
        if not self._pending and not self._active_by_session and not any(t.status in ("queued", "starting", "running", "cancelling") for t in self._turns.values()):
            if self._idle_anchor is None:
                self._idle_anchor = time.monotonic()

    def _dispatch_loop(self) -> None:
        while True:
            with self._cond:
                while not self._stopping and not any(t.session_id not in self._active_by_session for t in self._pending):
                    self._cond.wait()
                if self._stopping:
                    return
                turn = next(t for t in self._pending if t.session_id not in self._active_by_session); self._pending.remove(turn)
                turn.status, turn.started_at = "starting", time.time()
                turn.deadline = time.monotonic() + turn.timeout_sec
                self._active_by_session[turn.session_id] = turn.turn_id; self._idle_anchor = None
                thread = threading.Thread(target=self._worker_main, args=(turn,), name=f"codex-turn-{turn.turn_id[:8]}", daemon=True)
                self._workers[turn.turn_id] = thread
                try:
                    thread.start()
                except RuntimeError as exc:
                    # Atomic rollback: no thread registered, settle failed, release only our slot.
                    self._workers.pop(turn.turn_id, None)
                    if turn.status in ("starting", "running", "cancelling"):
                        turn.status, turn.error, turn.finished_at = "failed", "THREAD_START_FAILED", time.time()
                    self._cleanup_slot(turn)
                    self._log.write("turn_internal_error", turn_id=turn.turn_id, error="THREAD_START_FAILED")
                    self._cond.notify_all(); continue
                self._log.write("turn_started", turn_id=turn.turn_id, status="starting")

    def _write_stdin(self, stream: Any, payload: bytes) -> None:
        """Write prompt bytes off the main worker thread and close stdin; pipe errors are expected."""
        def record(name: str) -> None:
            with self._stdin_lock:
                self._last_stdin_error = name
                self._stdin_errors[id(stream)] = name

        try:
            data = payload.encode("utf-8") if isinstance(payload, str) else (payload if isinstance(payload, (bytes, bytearray)) else b"")
            stream.write(data)
        except Exception as exc:
            record(type(exc).__name__)  # immediately, before any close() attempt
            try:
                stream.close()
            except Exception as close_exc:
                sys.stderr.write(f"codex-daemon stdin close failed: {type(close_exc).__name__}\n")
            return
        try:
            stream.close()
        except (BrokenPipeError, OSError, AttributeError) as exc:
            record(type(exc).__name__)

    def _await_process(self, process: Any, deadline: float | None, turn: Turn | None = None) -> bool:
        """Block until the process exits or the monotonic deadline elapses; True on timeout."""
        wait = getattr(process, "wait", None)
        while True:
            if turn is not None and (turn.cancel_requested or self._stopping):
                return True
            remaining = max(0.0, (deadline or 0.0) - time.monotonic())
            if remaining <= 0:
                return getattr(process, "poll", lambda: None)() is None
            poll = getattr(process, "poll", None)
            if callable(poll) and poll() is not None:
                return False
            try:
                if callable(wait):
                    wait(timeout=min(0.05, remaining)); continue
                return getattr(process, "poll", lambda: None)() is None
            except subprocess.TimeoutExpired:
                continue
            except (OSError, AttributeError):
                return getattr(process, "poll", lambda: None)() is None
            time.sleep(min(0.02, remaining))

    def _worker_main(self, turn: Turn) -> None:
        process: Any = None; outcome: str | None = None; cleanup_error: str | None = None
        try:
            remaining = max(0.0, (turn.deadline or 0.0) - time.monotonic())
            if remaining <= 0:
                with self._cond:
                    if turn.status in ("starting", "running"):
                        turn.status, turn.error, turn.finished_at = "failed", "TURN_TIMEOUT", time.time()
                return
            options: dict[str, Any] = {"stdin": subprocess.PIPE, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "cwd": turn.workspace}
            if os.name == "nt":
                options["creationflags"] = WINDOWS_NO_WINDOW
            else:
                options["start_new_session"] = True
            try:
                process = (self._runner or subprocess.Popen)(self._argv(turn), **options)
            except Exception as exc:
                outcome = "SPAWN_FAILED"; self._log.write("spawn_failed", turn_id=turn.turn_id, error="SPAWN_FAILED"); return
            # Publish `running` only after the process handle exists; re-check cancel/stopping under lock.
            with self._cond:
                turn.process = process
                pgid = getattr(process, "pid", None)
                if os.name != "nt" and isinstance(pgid, int) and pgid > 0:
                    turn.pgid = pgid  # session leader: pid == pgid
                stop_now = turn.cancel_requested or self._stopping
                if stop_now:
                    if turn.status in ("starting", "running", "cancelling"):
                        turn.status = "cancelling"
                        turn.error = "CANCELLED" if turn.cancel_requested else "DAEMON_SHUTDOWN"
                elif turn.status in ("starting", "running") and not turn.cancel_requested:
                    turn.status = "running"
            if stop_now:
                cleanup_error = self._terminate_tree(process, turn.pgid)
                with self._cond:
                    if turn.cleanup_error is None:
                        turn.cleanup_error = cleanup_error
                    if turn.status not in TERMINAL_STATES and turn.error is None:
                        turn.error = "CANCELLED" if turn.cancel_requested else "DAEMON_SHUTDOWN"
                return
            # Any non-timeout failure during prompt handling must still kill/reap the child before
            # the session slot is released in _settle's finally.
            try:
                stdin_stream = getattr(process, "stdin", None)
                with self._stdin_lock:
                    self._last_stdin_error = None
                    self._stdin_errors.pop(id(stdin_stream), None)
                # Encoding happens inside the writer thread, never on the worker before start().
                writer = threading.Thread(target=self._write_stdin, args=(stdin_stream, turn.prompt), name="codex-stdin", daemon=True)
                writer.start()
                timed_out = self._await_process(process, turn.deadline, turn)
                if not timed_out:
                    poll = getattr(process, "poll", None)
                    returncode = poll() if callable(poll) else getattr(process, "returncode", None)
                    writer.join(timeout=2.0)
                    stdin_incomplete = writer.is_alive()
                    with self._stdin_lock:
                        stdin_error = self._stdin_errors.pop(id(stdin_stream), None)
                    if stdin_error is None and getattr(self._write_stdin, "__func__", None) is not CodexDaemon._write_stdin:
                        stdin_error = self._last_stdin_error
                    if stdin_error is not None or stdin_incomplete:
                        # A child may exit 0 after closing stdin early, or the writer may still be
                        # blocked when the child exits: the prompt was not confirmed delivered.
                        cleanup_error = self._terminate_tree(process, turn.pgid)
                        with self._cond:
                            if turn.cleanup_error is None:
                                turn.cleanup_error = cleanup_error
                            turn.returncode, turn.finished_at = returncode, time.time()
                            turn.status, turn.error = "failed", "STDIN_WRITE_FAILED"
                        return
                    with self._cond:
                        needs_cleanup = bool(turn.cancel_requested or self._stopping or turn.status == "cancelling")
                        if not needs_cleanup and turn.status == "running":
                            turn.returncode, turn.finished_at = returncode, time.time()
                            turn.status = "completed" if returncode == 0 else "failed"; turn.error = None if returncode == 0 else "TURN_FAILED"
                            return
                    if needs_cleanup:
                        cleanup_error = self._terminate_tree(process, turn.pgid)
                        with self._cond:
                            if turn.cleanup_error is None:
                                turn.cleanup_error = cleanup_error
                            turn.returncode = returncode
                            turn.status = "cancelling"
                            turn.error = "CANCELLED" if turn.cancel_requested else "DAEMON_SHUTDOWN"
                        return
                else:
                    cleanup_error = self._terminate_tree(process, turn.pgid)
                    cancel_or_stop = False
                    with self._cond:
                        if turn.cleanup_error is None:
                            turn.cleanup_error = cleanup_error
                        if turn.cancel_requested:
                            turn.status, turn.error = "cancelling", "CANCELLED"
                            cancel_or_stop = True
                        elif self._stopping:
                            if turn.status not in TERMINAL_STATES:
                                turn.status, turn.error, turn.finished_at = "failed", "DAEMON_SHUTDOWN", time.time()
                            cancel_or_stop = True
                        elif turn.status in ("starting", "running", "cancelling"):
                            turn.status, turn.error, turn.finished_at = "failed", "TURN_TIMEOUT", time.time()
                    if not cancel_or_stop:
                        self._log.write("turn_timeout", turn_id=turn.turn_id, error="TURN_TIMEOUT")
            except Exception as exc:
                outcome = "INTERNAL_ERROR"; cleanup_error = self._terminate_tree(process, turn.pgid)
                with self._cond:
                    if turn.cleanup_error is None:
                        turn.cleanup_error = cleanup_error
                    if turn.status in ("starting", "running", "cancelling"):
                        turn.status, turn.error, turn.finished_at = "failed", "INTERNAL_ERROR", time.time()
                self._log.write("communicate_failed", turn_id=turn.turn_id, error="COMMUNICATE_FAILED")
        except BaseException as exc:
            outcome = "INTERNAL_ERROR"; self._log.write("turn_internal_error", turn_id=turn.turn_id, error="WORKER_UNHANDLED")
        finally:
            self._settle(turn, process, outcome, cleanup_error)

    def _settle(self, turn: Turn, process: Any, outcome: str | None, cleanup_error: str | None) -> None:
        with self._cond:
            if turn.cleanup_error is None and cleanup_error is not None:
                turn.cleanup_error = cleanup_error
            cleanup = turn.cleanup_error
            if turn.status in ("running", "cancelling"):
                if turn.status == "cancelling":
                    if cleanup is None and turn.cancel_requested:
                        turn.status, turn.error = "cancelled", "CANCELLED"
                    else:
                        turn.status = "failed"
                        turn.error = turn.error or ("CANCELLED" if turn.cancel_requested else "CLEANUP_FAILED")
                else:
                    turn.status, turn.error = "failed", outcome or "INTERNAL_ERROR"
                turn.finished_at = time.time()
            if turn.status == "starting":
                if turn.cancel_requested and cleanup is None:
                    turn.status, turn.error = "cancelled", "CANCELLED"
                else:
                    turn.status, turn.error = "failed", outcome or ("CANCELLED" if turn.cancel_requested else "INTERNAL_ERROR")
                turn.finished_at = time.time()
            if cleanup is not None and turn.status in ("cancelled", "completed"):
                turn.status = "failed"
                turn.error = turn.error or "CLEANUP_FAILED"
            if turn.returncode is None and process is not None:
                turn.returncode = getattr(process, "returncode", None)
            self._cleanup_slot(turn); final_status, final_error = turn.status, turn.error; self._cond.notify_all()
        self._log.write("turn_finished", turn_id=turn.turn_id, status=final_status, error=final_error or "NONE")

    def _supervisor_loop(self) -> None:
        while True:
            if self._sigterm_received:
                self._honor_sigterm()
                return
            with self._cond:
                if self._stopping:
                    return
                now = time.monotonic()
                idle = (self._published and self._idle_anchor is not None and self._idle_ttl_sec > 0
                        and not self._pending and not self._active_by_session
                        and not any(t.status in ACTIVE_STATES for t in self._turns.values())
                        and now - self._idle_anchor >= self._idle_ttl_sec)
                if not idle:
                    self._cond.wait(timeout=self._poll_interval); continue
                # Atomic decision under _cond: once _stopping flips, submit_turn returns 503.
                self._stopping = True; self._shutdown_reason = "IDLE_TTL"
                self._cond.notify_all()
            self._log.write("idle_ttl_expired", count=1); self.initiate_shutdown("IDLE_TTL"); return

    def _terminate_tree(self, process: Any, pgid: Any = None) -> str | None:
        """Kill the whole process group/tree and reap it; return cleanup_error or None."""
        pid = pgid if isinstance(pgid, int) and pgid > 0 else getattr(process, "pid", None)
        if not isinstance(pid, int) or pid <= 0:
            # A test double with no pid has nothing to kill or reap.
            wait = getattr(process, "wait", None)
            if callable(wait):
                try:
                    wait(timeout=5)
                    return None
                except (subprocess.TimeoutExpired, OSError):
                    return "REAP_FAILED"
            return None
        error: str | None = None
        if os.name == "nt":
            try:
                done = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      creationflags=WINDOWS_NO_WINDOW, timeout=10, check=False)
                if done.returncode != 0:
                    error = "TASKKILL_FAILED"  # never swallow failure just because the root already exited
            except (OSError, subprocess.SubprocessError):
                error = "TASKKILL_FAILED"
            if error is not None:
                kill = getattr(process, "kill", None)
                if callable(kill):
                    try:
                        kill()
                    except OSError:
                        error = "KILL_FALLBACK_FAILED"
        else:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                # Group already gone: treat as clean, but leave an explicit audit trail.
                self._log.write("daemon_event", error="KILLPG_ALREADY_GONE")
            except OSError:
                error = "KILLPG_FAILED"
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            if error is None:
                error = "REAP_TIMEOUT"
        except (OSError, AttributeError):
            if error is None and getattr(process, "poll", lambda: 0)() is None:
                error = "REAP_FAILED"
        if error is not None:
            self._log.write("daemon_error", error=error)
        return error

class CodexRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = READ_TIMEOUT_SEC

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(READ_TIMEOUT_SEC)

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=True).encode("utf-8")
        self.send_response(status); self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body))); self.send_header("Connection", "close")
        self.end_headers(); self.close_connection = True; self.wfile.write(body)

    def _read_json(self) -> Any:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError as exc:
            raise DaemonError("INVALID_CONTENT_LENGTH", "Content-Length must be an integer.") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            raise DaemonError("INVALID_CONTENT_LENGTH", "Request body is too large or invalid.")
        raw = self.rfile.read(length) if length else b""
        try:
            data = json.loads(raw.decode("utf-8")) if raw else None
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DaemonError("INVALID_JSON", "Request body must be valid UTF-8 JSON.") from exc
        if not isinstance(data, dict):
            raise DaemonError("INVALID_JSON", "Request body must be a JSON object.")
        return data

    def _discard_request_body(self, limit: int = MAX_BODY_BYTES) -> None:
        """Bounded best-effort drain of an unread body so close() does not reset the peer."""
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except (TypeError, ValueError) as exc:
            sys.stderr.write(f"codex-daemon body drain skipped invalid length: {type(exc).__name__}\n")
            return
        if length <= 0 or length > limit:
            return
        remaining = length
        while remaining > 0:
            try:
                chunk = self.rfile.read(min(remaining, 8192))
            except (OSError, ValueError) as exc:
                sys.stderr.write(f"codex-daemon body drain aborted: {type(exc).__name__}\n")
                return
            if not chunk:
                return
            remaining -= len(chunk)

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_OPTIONS(self) -> None:
        self._handle("OPTIONS")

    def do_PUT(self) -> None:
        self._handle("PUT")

    def do_DELETE(self) -> None:
        self._handle("DELETE")

    def do_PATCH(self) -> None:
        self._handle("PATCH")

    def do_HEAD(self) -> None:
        self._handle("HEAD")

    def _handle(self, method: str) -> None:
        daemon: CodexDaemon = self.server.daemon  # type: ignore[attr-defined]
        try:
            try:
                path = urlsplit(self.path).path
            except (ValueError, TypeError):
                raise DaemonError("INVALID_URL", "Malformed request target.", 400) from None
            parts = path.split("/")
            if method == "GET" and path == "/health":
                self._send(200, daemon.health()); return
            if not daemon.authorized(self.headers.get("Authorization")):
                daemon._log.write("auth_rejected", route="other", error="UNAUTHORIZED")
                self._send(401, {"ok": False, "error": "UNAUTHORIZED", "message": "Valid Bearer token required."}); return
            if method == "POST" and path == "/turns":
                try:
                    daemon.ensure_accepting()  # 503 wins before parsing/validating the JSON body
                except DaemonError as exc:
                    if exc.status == 503:
                        self._discard_request_body()
                    raise
                self._send(202, daemon.submit_turn(self._read_json()))
            elif method == "GET" and len(parts) == 3 and parts[1] == "turns":
                self._send(200, daemon.get_turn(parts[2]))
            elif method == "POST" and len(parts) == 4 and parts[1] == "turns" and parts[3] == "cancel":
                self._send(200, daemon.cancel_turn(parts[2]))
            elif method == "POST" and path == "/shutdown":
                self._send(200, daemon.initiate_shutdown("SHUTDOWN"))
            elif method not in ("GET", "POST"):
                raise DaemonError("METHOD_NOT_ALLOWED", "Method not allowed.", 405)
            elif path in ("/health", "/turns", "/shutdown") or path.startswith("/turns/"):
                raise DaemonError("METHOD_NOT_ALLOWED", "Method not allowed.", 405)
            else:
                raise DaemonError("NOT_FOUND", "Unknown endpoint.", 404)
        except DaemonError as exc:
            self._send(exc.status, exc.payload())
        except Exception as exc:
            daemon._log.write("request_error", route="other", error="INTERNAL_ERROR")
            try:
                self._send(500, {"ok": False, "error": "INTERNAL_ERROR", "message": "Internal daemon error."})
            except OSError as send_exc:
                daemon._log.write("response_error", route="other", error="RESPONSE_FAILED")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Single-instance loopback Codex daemon (stdlib only).")
    parser.add_argument("--codex-home", default=None); parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--idle-ttl-sec", type=float, default=DEFAULT_IDLE_TTL_SEC); parser.add_argument("--timeout-sec", type=float, default=DEFAULT_TURN_TIMEOUT_SEC)
    args = parser.parse_args(argv); daemon = CodexDaemon(args.codex_home, port=args.port, idle_ttl_sec=args.idle_ttl_sec, timeout_sec=args.timeout_sec)
    # Install SIGTERM before any listener/discovery is published so a signal is never missed.
    if hasattr(signal, "SIGTERM"):
        try:
            # Lock-free and log-free: only flag the request; normal threads perform the shutdown.
            signal.signal(signal.SIGTERM, lambda *_: setattr(daemon, "_sigterm_received", True))
        except (ValueError, OSError):
            daemon._log.write("daemon_error", error="SIGTERM_INSTALL_FAILED")
    try:
        daemon.start()
    except AlreadyRunningError as exc:
        sys.stderr.write(f"codex-daemon already running ({exc.error_type or 'LOCK_HELD'})\n"); return 1
    except (DaemonError, OSError, ValueError) as exc:
        sys.stderr.write(f"codex-daemon failed to start ({type(exc).__name__})\n"); return 1
    try:
        daemon.wait()
    except KeyboardInterrupt:
        daemon.stop("SIGINT")
    finally:
        daemon.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
