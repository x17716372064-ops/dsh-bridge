#!/usr/bin/env python3
"""Codex backend bridge for the DeepSeek Harness bridge protocol.

Pure Python standard library (3.11+). The module mirrors the DSH bridge's
workspace/session/model/binding/send/wait/delete contract while talking to the
Codex CLI and ``state_5.sqlite``. It never modifies ``config.toml`` and never
reads credential fields such as api_key, env_key or base_url.

Read-only discovery opens SQLite with a read-only URI. When the database has a
live WAL/journal, a private snapshot is queried so the Codex home is untouched.
Bridge state lives in ``codex_home/commander-bridge.json`` and is written
atomically; it stores pending bridge-created sessions, model overrides, and the
last turn's runtime state. A separate process can wait for a running turn by
polling that state file (used by ``wait_cli.py --backend codex``).

Public API: ``CodexBridge`` plus module-level wrappers with the same method
names. List methods return Python lists; action methods return dicts carrying
``ok: True`` and DSH-aligned field names.
"""

from __future__ import annotations

import atexit
import contextlib
import ctypes
import errno
import hashlib
import http.client
import json
import math
import ntpath
import os
import posixpath
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

if os.name == "nt":
    import msvcrt
else:  # pragma: no cover - exercised on POSIX hosts
    import fcntl


MAX_TOOL_WAIT_TIMEOUT_SEC = 120.0
DEFAULT_TOOL_WAIT_TIMEOUT_SEC = 120.0
DEFAULT_SANDBOX_MODE = "read-only"
SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access")
STATE_FILE_NAME = "commander-bridge.json"
STATE_VERSION = 1
CODEX_DB_NAME = "state_5.sqlite"
PENDING_PREFIX = "codex-pending-"
CODEX_VERSION_TIMEOUT_SEC = 10.0
CODEX_DELETE_TIMEOUT_SEC = 30.0
STATE_LOCK_TIMEOUT_SEC = 15.0
WORKER_LOCK_TIMEOUT_SEC = 15.0
DEFAULT_STALE_AFTER_SEC = 600.0
STALE_JOB_AFTER_SEC = 600.0
PREVIEW_MAX_CHARS = 120
DAEMON_DISCOVERY_NAME = "codex-daemon.json"
DAEMON_HEALTH_TIMEOUT_SEC = 2.0
DAEMON_DEFAULT_TIMEOUT_SEC = 5.0
_MODEL_CONFIG_KEYS = ("model", "model_provider", "model_reasoning_effort", "model_catalog_json")
_WINDOWS_PATH_RE = re.compile(r"^[A-Za-z]:")
_TURN_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
DEFAULT_PROVIDER_POLICY = {"primary_provider": "codex", "fallback_provider": None}
_UNSET = object()
# Only explicit quota / usage-limit signals count; ordinary syntax, auth,
# timeout, network or model errors must never trigger a provider fallback.
_QUOTA_EXHAUSTED_RE = re.compile(
    r"insufficient[_ ]quota|quota[_ ]?(?:exceeded|exhausted)|exceeded\s+(?:your\s+)?quota|out\s+of\s+quota"
    r"|usage[_ ]?limit[\s_-]*(?:exceeded|reached|hit|exhausted)|billing\s+hard\s+limit|insufficient\s+credits?"
    r"|credit\s+balance\s+(?:is\s+)?(?:too\s+low|exhausted|depleted|insufficient)"
    r"|rate[\s_-]*limit(?:s|ed|ing)?[\s_-]*(?:exceeded|reached|hit|error)|too\s+many\s+requests"
    r"|额度(?:已)?耗尽|配额(?:已)?(?:耗尽|用尽)|用量上限|(?<![0-9A-Za-z_-])429(?![0-9A-Za-z_-])(?!\.\d)(?!\s*(?:ms|milliseconds?|seconds?|secs?|s)\b)",
    re.IGNORECASE,
)

_REGISTRY_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, Any] = {}
_DETACHED_WORKERS: list[Any] = []


def _retain_detached_worker(process: Any) -> None:
    """Remember a spawned worker so its handle is reaped without warnings."""
    if not isinstance(process, subprocess.Popen):
        return
    with _REGISTRY_GUARD:
        _DETACHED_WORKERS[:] = [item for item in _DETACHED_WORKERS if item.poll() is None]
        _DETACHED_WORKERS.append(process)


def _prune_detached_workers(wait_sec: float = 0.0) -> None:
    with _REGISTRY_GUARD:
        workers = list(_DETACHED_WORKERS)
    if not workers:
        return
    for process in workers:
        if wait_sec > 0 and process.poll() is None:
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                process.wait(timeout=wait_sec)
    with _REGISTRY_GUARD:
        _DETACHED_WORKERS[:] = [item for item in workers if item.poll() is None]


atexit.register(_prune_detached_workers, 0.0)


class CodexBridgeError(Exception):
    """A structured Codex bridge failure (mapped by the MCP layer)."""

    def __init__(self, code: str, message: str, payload: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.payload: dict[str, Any] = dict(payload) if payload is not None else {}


class _DaemonDispatchUnavailable(Exception):
    """Internal: the daemon could not accept the turn, so the local worker path may run."""


def _thread_lock(key: str) -> Any:
    with _REGISTRY_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            # Session reservations are acquired by the caller and released by
            # the background turn worker, so they must not be owner-bound.
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


class _FileLock:
    """A tiny cross-process exclusive lock held for a state transaction."""

    def __init__(self, path: Path, timeout: float) -> None:
        self.path = path
        self.timeout = max(0.0, timeout)
        self._handle: Any = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            deadline = time.monotonic() + self.timeout
            while True:
                try:
                    handle.seek(0)
                    if os.name == "nt":
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._handle = handle
                    return
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"timed out locking {self.path.name}") from None
                    time.sleep(0.01)
        except BaseException:
            if self._handle is None:
                handle.close()
            raise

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
        except OSError:
            pass
        finally:
            handle.close()


@contextlib.contextmanager
def _exclusive_lock(path: Path, key: str, timeout: float) -> Iterator[None]:
    lock = _thread_lock(key)
    acquired = lock.acquire(timeout=timeout) if timeout > 0 else lock.acquire(blocking=False)
    if not acquired:
        raise TimeoutError(f"timed out waiting for {key}")
    file_lock = _FileLock(path, timeout)
    try:
        file_lock.acquire()
    except BaseException:
        lock.release()
        raise
    try:
        yield
    finally:
        file_lock.release()
        lock.release()


class _SessionReservation:
    """Non-blocking per-session lock shared by threads and processes."""

    def __init__(self, home: Path, home_key: str, session_id: str) -> None:
        self._thread_lock = _thread_lock(f"session:{home_key}:{session_id}")
        token = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:40]
        self._file_lock = _FileLock(home / "locks" / f"{token}.lock", 0.0)
        self._held = False

    def acquire(self) -> bool:
        if not self._thread_lock.acquire(blocking=False):
            return False
        try:
            self._file_lock.acquire()
        except (TimeoutError, OSError):
            self._thread_lock.release()
            return False
        self._held = True
        return True

    def release(self) -> None:
        if not self._held:
            return
        self._held = False
        self._file_lock.release()
        self._thread_lock.release()


def _is_windows_path(value: str) -> bool:
    return (
        bool(_WINDOWS_PATH_RE.match(value))
        or value.startswith("\\\\")
        or value.startswith("//")
        or "\\" in value
    )


def normalize_workspace_path(raw: str) -> str:
    """Normalize like the DSH bridge: Windows separators/case, POSIX as-is."""
    trimmed = raw.strip()
    if not trimmed:
        return ""
    if _is_windows_path(trimmed):
        normalized = ntpath.normpath(trimmed.replace("/", "\\"))
        drive, tail = ntpath.splitdrive(normalized)
        root_length = len(drive) + (1 if tail[:1] in ("\\", "/") else 0)
        while len(normalized) > max(root_length, 1) and normalized.endswith("\\"):
            normalized = normalized[:-1]
        if re.match(r"^[a-z]:", normalized):
            normalized = normalized[0].upper() + normalized[1:]
        return normalized
    normalized = posixpath.normpath(trimmed)
    while len(normalized) > 1 and normalized.endswith("/"):
        normalized = normalized[:-1]
    return normalized


def workspace_key(raw: str) -> str:
    normalized = normalize_workspace_path(raw)
    return normalized.lower() if _is_windows_path(normalized) else normalized


def workspace_name(normalized_path: str) -> str:
    if not normalized_path:
        return ""
    base = ntpath.basename(normalized_path) if _is_windows_path(normalized_path) else posixpath.basename(normalized_path)
    return base or normalized_path


def _now_ms() -> int:
    return int(time.time() * 1000)


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    return None


def _safe_text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _preview(raw: Any, fallback: Any = None) -> str:
    """First non-empty line, whitespace collapsed, at most 120 code points."""
    text = raw if isinstance(raw, str) and raw.strip() else fallback
    if not isinstance(text, str):
        return ""
    for line in text.splitlines():
        collapsed = " ".join(line.split())
        if collapsed:
            if len(collapsed) > PREVIEW_MAX_CHARS:
                return collapsed[: PREVIEW_MAX_CHARS - 1] + "…"
            return collapsed
    return ""


def resolve_codex_home() -> Path:
    override = os.environ.get("DSH_BRIDGE_CODEX_HOME", "").strip()
    if override:
        raw = os.path.expanduser(override)
        # Lexically collapse `..` only: never follow symlinks/junctions here,
        # so _turns_dir()/_worker_main() can still reject them explicitly.
        return Path(os.path.normpath(os.path.abspath(raw)))
    raw = str(Path.home() / ".codex")
    return Path(os.path.normpath(os.path.abspath(raw)))


def resolve_codex_bin() -> str:
    override = os.environ.get("DSH_BRIDGE_CODEX_BIN", "").strip()
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_file():
            return str(candidate)
        raise CodexBridgeError(
            "CODEX_NOT_FOUND",
            f"DSH_BRIDGE_CODEX_BIN points to a missing Codex executable: {candidate}",
        )
    found = shutil.which("codex")
    if found:
        return found
    if os.name == "nt":
        candidate = resolve_codex_home() / "plugins" / ".plugin-appserver" / "codex.exe"
        if candidate.is_file():
            return str(candidate)
    raise CodexBridgeError(
        "CODEX_NOT_FOUND",
        "Codex CLI not found. Set DSH_BRIDGE_CODEX_BIN or install codex on PATH.",
    )


def _default_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "default_workspace": None,
        "default_session_id": None,
        "pending_sessions": {},
        "session_models": {},
        "last_turn": {},
        "aliases": {},
        "deleted_sessions": {},
        "managed_session_ids": [],
        "archived_sessions": {},
        "provider_policy": dict(DEFAULT_PROVIDER_POLICY),
    }


def _normalize_state(raw: Any) -> dict[str, Any]:
    state = _default_state()
    if not isinstance(raw, dict):
        return state
    for key in ("default_workspace", "default_session_id"):
        value = raw.get(key)
        state[key] = value if isinstance(value, str) and value else None
    for key in ("pending_sessions", "session_models", "last_turn", "aliases", "deleted_sessions"):
        value = raw.get(key)
        if isinstance(value, dict):
            state[key] = value
    managed = raw.get("managed_session_ids")
    if isinstance(managed, list):
        seen: set[str] = set()
        for item in managed:
            if not isinstance(item, str):
                continue
            trimmed = item.strip()
            if trimmed and trimmed not in seen:
                seen.add(trimmed)
                state["managed_session_ids"].append(trimmed)
    if "provider_policy" not in raw:
        # Old states without the key keep the default; any present policy must
        # be complete and valid, otherwise report corruption and never overwrite.
        state["provider_policy"] = dict(DEFAULT_PROVIDER_POLICY)
    else:
        policy = raw.get("provider_policy")
        primary = policy.get("primary_provider") if isinstance(policy, dict) else None
        fallback = policy.get("fallback_provider") if isinstance(policy, dict) else None
        valid = (
            isinstance(policy, dict)
            and {"primary_provider", "fallback_provider"} <= set(policy)
            and isinstance(primary, str) and bool(primary.strip())
            and (fallback is None or (isinstance(fallback, str) and bool(fallback.strip())))
        )
        if not valid:
            raise CodexBridgeError("STATE_CORRUPT", "Bridge state provider_policy is incomplete or malformed.")
        primary = primary.strip()
        fallback = fallback.strip() if fallback is not None else None
        if fallback == primary:
            raise CodexBridgeError("STATE_CORRUPT", "Bridge state fallback_provider must differ from primary_provider.")
        state["provider_policy"] = {"primary_provider": primary, "fallback_provider": fallback}
    archived = raw.get("archived_sessions")
    if isinstance(archived, dict):
        for key, value in archived.items():
            if not isinstance(key, str) or not key.strip():
                continue
            if isinstance(value, Mapping) and value.get("archived") is True:
                stamp = _as_int(value.get("archived_at"))
                state["archived_sessions"][key.strip()] = {"archived": True, "archived_at": stamp if stamp is not None and stamp > 0 else None}
            elif value is True:
                state["archived_sessions"][key.strip()] = {"archived": True, "archived_at": None}
    return state


def _resolve_alias(state: Mapping[str, Any], session_id: str, limit: int = 8) -> str:
    aliases = state.get("aliases")
    if not isinstance(aliases, Mapping):
        return session_id
    current = session_id
    for _ in range(limit):
        target = aliases.get(current)
        if not isinstance(target, str) or not target or target == current:
            break
        current = target
    return current


def _thread_id_from_event(event: Mapping[str, Any]) -> str | None:
    for key in ("thread_id", "threadId"):
        value = event.get(key)
        if isinstance(value, str) and value:
            return value
    for key in ("thread", "session"):
        value = event.get(key)
        if isinstance(value, Mapping):
            for inner in ("id", "thread_id", "threadId"):
                found = value.get(inner)
                if isinstance(found, str) and found:
                    return found
    item = event.get("item")
    if isinstance(item, Mapping) and item.get("type") == "thread":
        for inner in ("id", "thread_id", "threadId"):
            found = item.get(inner)
            if isinstance(found, str) and found:
                return found
    return None


def _assistant_text(item: Mapping[str, Any]) -> str:
    text = item.get("text")
    if isinstance(text, str):
        return text
    content = item.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, Mapping):
                value = part.get("text")
                if isinstance(value, str):
                    parts.append(value)
        return "".join(parts)
    return ""


def _event_error(event: Mapping[str, Any]) -> str:
    error = event.get("error")
    if isinstance(error, Mapping):
        for key in ("message", "error"):
            value = error.get(key)
            if isinstance(value, str) and value:
                return value
    if isinstance(error, str) and error:
        return error
    for key in ("message", "detail"):
        value = event.get(key)
        if isinstance(value, str) and value:
            return value
    return "Codex reported a failed turn."


def _trim(text: str, limit: int = 2000) -> str:
    value = text.strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _is_quota_exhausted_error(text: Any) -> bool:
    """Return True only when ``text`` carries an explicit quota/limit signal."""
    if not isinstance(text, str) or not text:
        return False
    return _QUOTA_EXHAUSTED_RE.search(text) is not None


def _log_fallback_skip(reason: str) -> None:
    print(f"codex-bridge: provider fallback skipped: {reason}", file=sys.stderr)

_WIN_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WIN_SYNCHRONIZE = 0x00100000
_WIN_WAIT_OBJECT_0 = 0x00000000
_WIN_WAIT_TIMEOUT = 0x00000102
_WIN_WAIT_FAILED = 0xFFFFFFFF
_WIN_ERROR_ACCESS_DENIED = 5
_WIN_ERROR_INVALID_PARAMETER = 87


def _windows_kernel32() -> Any:
    """Return a configured kernel32 winapi facade (tests may patch this)."""
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def _windows_pid_alive(pid: int) -> bool:
    """WaitForSingleObject-based probe; exit code 259 is *not* treated as alive."""
    kernel32 = _windows_kernel32()
    access = _WIN_PROCESS_QUERY_LIMITED_INFORMATION | _WIN_SYNCHRONIZE
    handle = kernel32.OpenProcess(access, False, pid)
    if not handle:
        error = ctypes.get_last_error()
        if error == _WIN_ERROR_INVALID_PARAMETER:
            return False
        if error == _WIN_ERROR_ACCESS_DENIED:
            return True
        # Any other failure is uncertain; never risk reclaiming a live turn.
        return True
    try:
        result = kernel32.WaitForSingleObject(handle, 0)
        if result == _WIN_WAIT_OBJECT_0:
            return False
        if result == _WIN_WAIT_TIMEOUT:
            return True
        if result == _WIN_WAIT_FAILED:
            error = ctypes.get_last_error()
            if error == _WIN_ERROR_ACCESS_DENIED:
                return True
        # Unknown wait result: be conservative.
        return True
    finally:
        kernel32.CloseHandle(handle)


def _windows_process_create_time(pid: int) -> int | None:
    """Return the process creation FILETIME as an int, or None if unknown."""
    from ctypes import wintypes

    kernel32 = _windows_kernel32()
    handle = kernel32.OpenProcess(_WIN_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        creation = wintypes.FILETIME()
        exit_time = wintypes.FILETIME()
        kernel_time = wintypes.FILETIME()
        user_time = wintypes.FILETIME()
        if not kernel32.GetProcessTimes(
            handle, ctypes.byref(creation), ctypes.byref(exit_time),
            ctypes.byref(kernel_time), ctypes.byref(user_time),
        ):
            return None
        return (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
    finally:
        kernel32.CloseHandle(handle)


def _linux_process_start_time(pid: int) -> int | None:
    stat = ""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        stat = ""
    closing = stat.rfind(")")
    if closing < 0:
        return None
    fields = stat[closing + 2:].split()
    if len(fields) <= 19:
        return None
    return int(fields[19]) if fields[19].isdigit() else None


def _process_create_time(pid: Any) -> int | None:
    """Best-effort process birth marker used to detect PID reuse."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    value: int | None = None
    try:
        if os.name == "nt":
            value = _windows_process_create_time(pid)
        elif sys.platform.startswith("linux"):
            value = _linux_process_start_time(pid)
    except Exception:
        value = None
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _posix_pid_alive(pid: int) -> bool:
    """POSIX probe: only ever waitpid() the exact target pid, never -1."""
    try:
        os.waitpid(pid, getattr(os, "WNOHANG", 1))
    except ChildProcessError:
        # Not our direct child (or already reaped by its own parent).
        _ = pid
    except OSError:
        # Permission/platform limitation: fall through to the kill probe.
        _ = pid
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as error:
        if error.errno == errno.ESRCH:
            return False
        return True
    # A zombie still accepts signal 0 but is not a running worker.
    if sys.platform.startswith("linux"):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
            closing = stat.rfind(")")
            if closing >= 0 and stat[closing + 2:closing + 3] == "Z":
                return False
        except OSError:
            # /proc may be unavailable; the kill probe above already succeeded.
            return True
    return True


def _is_pid_alive(pid: Any) -> bool:
    """Best-effort liveness probe that treats permission errors as alive."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        if os.name == "nt":
            return _windows_pid_alive(pid)
        return _posix_pid_alive(pid)
    except PermissionError:
        return True
    except OSError as error:
        if getattr(error, "winerror", None) == 5 or error.errno == errno.EPERM:
            return True
        # Unknown probe failures are treated conservatively as alive.
        return True
    except Exception:
        # ctypes or platform failures are uncertain; never report as dead.
        return True


def _is_valid_turn_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_TURN_ID_RE.fullmatch(value))


def _is_link_or_reparse(path: Path) -> bool:
    """True for symlinks / reparse points (and when the check itself fails)."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if getattr(info, "st_reparse_tag", 0) not in (0, None):
        return True
    attrs = getattr(info, "st_file_attributes", 0)
    if isinstance(attrs, int) and attrs & 0x0400:
        return True
    return bool(getattr(info, "st_mode", 0) & 0o120000 == 0o120000)


class CodexBridge:
    """Deep module implementing the Codex backend bridge semantics."""

    def __init__(
        self,
        codex_home: str | os.PathLike[str] | None = None,
        codex_bin: str | os.PathLike[str] | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        stale_after_sec: float | None = None,
        daemon: bool | None = None,
    ) -> None:
        home = resolve_codex_home() if codex_home is None else Path(os.fspath(codex_home)).expanduser()
        self.codex_home = home
        self._codex_bin = None if codex_bin is None else str(Path(os.fspath(codex_bin)).expanduser())
        self._clock = clock
        self._sleep = sleep
        self._daemon_override = daemon
        self._home_key = os.path.normcase(str(home.resolve()))
        if stale_after_sec is None:
            raw_stale = os.environ.get("DSH_BRIDGE_CODEX_STALE_AFTER_SEC", "").strip()
            try:
                stale_after_sec = float(raw_stale) if raw_stale else DEFAULT_STALE_AFTER_SEC
            except ValueError:
                stale_after_sec = DEFAULT_STALE_AFTER_SEC
        self._stale_after_sec = max(0.0, float(stale_after_sec))

    @property
    def state_path(self) -> Path:
        return self.codex_home / STATE_FILE_NAME

    @property
    def _state_lock_path(self) -> Path:
        return self.codex_home / "commander-bridge.lock"

    @property
    def daemon_discovery_path(self) -> Path:
        return self.codex_home / DAEMON_DISCOVERY_NAME

    def _daemon_enabled(self) -> bool:
        if self._daemon_override is not None:
            return bool(self._daemon_override)
        return os.environ.get("DSH_BRIDGE_CODEX_DAEMON", "").strip() == "1"

    # ----- codex daemon client (read-only status + lazy launch) -------------
    def _read_daemon_discovery(self) -> dict[str, Any] | None:
        """Parse the private discovery file; invalid, non-loopback, unsafe or missing -> None."""
        try:
            raw = json.loads(self.daemon_discovery_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            return None
        if not isinstance(raw, Mapping) or raw.get("host") != "127.0.0.1":
            return None
        port = raw.get("port")
        token = raw.get("token")
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            return None
        if not isinstance(token, str) or not token:
            return None
        return {"host": "127.0.0.1", "port": port, "token": token}

    @staticmethod
    def _daemon_request(port: int, method: str, path: str, *, token: str | None = None,
                        body: Mapping[str, Any] | None = None, timeout: float = DAEMON_HEALTH_TIMEOUT_SEC) -> tuple[int, Any]:
        """Minimal loopback HTTP call; exceptions never include the bearer token or prompt."""
        headers: dict[str, str] = {"Connection": "close"}
        payload: bytes | None = None
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        connection = http.client.HTTPConnection("127.0.0.1", int(port), timeout=max(0.1, float(timeout)))
        try:
            connection.request(method, path, body=payload, headers=headers)
            response = connection.getresponse()
            raw = response.read(65536)
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else None
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                parsed = None
            return response.status, parsed
        finally:
            connection.close()

    @staticmethod
    def _expected_daemon_version() -> str:
        try:
            from . import codex_daemon as daemon_module
        except ImportError:
            import codex_daemon as daemon_module  # type: ignore[no-redef]
        return str(getattr(daemon_module, "DAEMON_VERSION", ""))

    def get_daemon_status(self) -> dict[str, Any]:
        """Sanitized daemon summary. Never returns the token; offline/missing -> running False."""
        expected = self._expected_daemon_version()
        status: dict[str, Any] = {
            "running": False, "pid": None, "daemon_version": None, "expected_version": expected,
            "version_match": False, "active_turns": 0, "queued_turns": 0,
        }
        discovery = self._read_daemon_discovery()
        if discovery is None:
            return status
        try:
            code, body = self._daemon_request(discovery["port"], "GET", "/health", timeout=DAEMON_HEALTH_TIMEOUT_SEC)
        except (OSError, http.client.HTTPException, ValueError):
            return status
        if code != 200 or not isinstance(body, Mapping) or body.get("ok") is not True:
            return status
        version = body.get("daemon_version") if isinstance(body.get("daemon_version"), str) else None
        pid = body.get("pid") if isinstance(body.get("pid"), int) and not isinstance(body.get("pid"), bool) else None

        def count(key: str) -> int:
            value = body.get(key)
            return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0

        status.update(running=True, pid=pid, daemon_version=version, version_match=version == expected,
                      active_turns=count("active_turns"), queued_turns=count("queued_turns"))
        return status

    def _spawn_daemon_process(self) -> subprocess.Popen[Any]:
        """Launch codex_daemon.py quietly: CREATE_NO_WINDOW (+breakaway attempt) on Windows, new session on POSIX."""
        command = [sys.executable, str(Path(__file__).resolve().parent / "codex_daemon.py"), "--codex-home", str(self.codex_home)]
        options: dict[str, Any] = {
            "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
            "close_fds": True, "env": self._subprocess_env(),
        }
        if os.name == "nt":
            base_flags = (getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                          | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))
            breakaway_flag = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
            try:
                process = subprocess.Popen(command, creationflags=base_flags | breakaway_flag, **options)
            except OSError as error:
                if getattr(error, "winerror", None) not in (None, 5, 87):
                    raise
                process = subprocess.Popen(command, creationflags=base_flags, **options)
        else:  # pragma: no cover - exercised on POSIX hosts
            options["start_new_session"] = True
            process = subprocess.Popen(command, **options)
        _retain_detached_worker(process)
        return process

    def ensure_daemon(self, timeout_sec: float = DAEMON_DEFAULT_TIMEOUT_SEC) -> dict[str, Any]:
        """Return a matching running daemon; restart mismatched versions and/or launch lazily."""
        try:
            timeout = max(0.2, float(timeout_sec))
        except (TypeError, ValueError):
            timeout = DAEMON_DEFAULT_TIMEOUT_SEC
        deadline = self._clock() + timeout
        status = self.get_daemon_status()
        if status["running"] and status["version_match"]:
            return status
        if status["running"]:
            old_pid = status.get("pid")
            if isinstance(old_pid, bool) or not isinstance(old_pid, int) or old_pid <= 0:
                old_pid = None
            discovery = self._read_daemon_discovery()
            if discovery is not None:
                try:
                    self._daemon_request(discovery["port"], "POST", "/shutdown", token=discovery["token"],
                                         body={}, timeout=min(1.0, timeout))
                except (OSError, http.client.HTTPException, ValueError) as error:
                    sys.stderr.write(f"codex-bridge daemon shutdown request failed: {type(error).__name__}\n")
            while True:
                pid_gone = old_pid is None or not _is_pid_alive(old_pid)
                try:
                    discovery_gone = not self.daemon_discovery_path.exists()
                except OSError:
                    discovery_gone = False
                if pid_gone and discovery_gone and not self.get_daemon_status()["running"]:
                    break
                if self._clock() >= deadline:
                    raise CodexBridgeError("DAEMON_SHUTDOWN_TIMEOUT", "The previous Codex daemon did not exit in time.")
                self._sleep(0.05)
        try:
            self._spawn_daemon_process()
        except OSError as error:
            raise CodexBridgeError("DAEMON_START_FAILED", f"Unable to launch the Codex daemon ({type(error).__name__}).") from error
        status = self.get_daemon_status()
        while self._clock() < deadline:
            if status["running"] and status["version_match"]:
                return status
            self._sleep(0.05)
            status = self.get_daemon_status()
        raise CodexBridgeError("DAEMON_START_FAILED", "The Codex daemon did not become ready in time.")

    def _require_codex_bin(self) -> str:
        if self._codex_bin is not None:
            if Path(self._codex_bin).is_file():
                return self._codex_bin
            raise CodexBridgeError(
                "CODEX_NOT_FOUND",
                f"Codex executable not found: {self._codex_bin}",
            )
        return resolve_codex_bin()

    def _subprocess_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["CODEX_HOME"] = str(self.codex_home)
        # Explicit codex_home must propagate so resolve_codex_home() in the
        # worker matches the parent even when no env override was set.
        env["DSH_BRIDGE_CODEX_HOME"] = str(self.codex_home)
        return env

    # ----- detached worker jobs --------------------------------------------

    def _turns_dir(self) -> Path:
        turns = self.codex_home / "bridge-turns"
        if _is_link_or_reparse(self.codex_home) or _is_link_or_reparse(turns):
            raise CodexBridgeError("INVALID_REQUEST", "bridge-turns directory must not be a link or reparse point.")
        return turns

    def _job_path(self, turn_id: str) -> Path:
        if not _is_valid_turn_id(turn_id):
            raise CodexBridgeError("INVALID_REQUEST", "turn_id must be a canonical UUID.")
        return self._turns_dir() / f"{turn_id}.job.json"

    def _output_path(self, turn_id: str) -> Path:
        if not _is_valid_turn_id(turn_id):
            raise CodexBridgeError("INVALID_REQUEST", "turn_id must be a canonical UUID.")
        return self._turns_dir() / f"{turn_id}.out"

    def _remove_job_file(self, turn_id: str) -> bool:
        if not _is_valid_turn_id(turn_id):
            return False
        try:
            turns = self._turns_dir()
            path = turns / f"{turn_id}.job.json"
            if path.parent != turns or _is_link_or_reparse(path) or _is_link_or_reparse(turns):
                return False
            with contextlib.suppress(OSError):
                path.unlink()
        except (CodexBridgeError, OSError):
            # Job cleanup is best-effort; a missing/unsafe path needs no action.
            return False
        return not path.exists()

    def _write_job_file(self, job_path: Path, job: Mapping[str, Any]) -> None:
        """Atomically persist a credential-free worker job (owner-readable)."""
        turn_id = job.get("turn_id")
        if not _is_valid_turn_id(turn_id):
            raise CodexBridgeError("INVALID_REQUEST", "turn_id must be a canonical UUID.")
        turns = self._turns_dir()
        expected = turns / f"{turn_id}.job.json"
        if job_path != expected:
            raise CodexBridgeError("INVALID_REQUEST", "Worker job path must stay inside bridge-turns.")
        turns.mkdir(parents=True, exist_ok=True)
        if _is_link_or_reparse(turns) or _is_link_or_reparse(job_path):
            raise CodexBridgeError("INVALID_REQUEST", "Worker job path must not be a link or reparse point.")
        descriptor, temp_name = tempfile.mkstemp(prefix=".turn-job-", suffix=".tmp", dir=str(turns))
        temp_path = Path(temp_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(job, handle, ensure_ascii=False)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            with contextlib.suppress(OSError):
                os.chmod(temp_path, 0o600)
            if _is_link_or_reparse(job_path):
                raise CodexBridgeError("INVALID_REQUEST", "Refusing to replace a linked job path.")
            os.replace(temp_path, job_path)
        except BaseException:
            with contextlib.suppress(OSError):
                temp_path.unlink()
            raise

    def _spawn_worker(self, job_path: Path) -> tuple[subprocess.Popen[Any], bool]:
        """Start a console-less worker; return ``(process, job_breakaway_requested)``.

        Windows uses CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP. The legacy
        console-detach flag is deliberately never passed: losing the console
        handle makes grandchild processes such as codex.exe/git.exe flash
        visible console windows, and Windows ignores CREATE_NO_WINDOW when the
        console-detach flag is combined with it.

        The returned boolean / persisted ``worker_job_breakaway`` only means
        the CREATE_BREAKAWAY_FROM_JOB flag was accepted for this spawn; it does
        NOT guarantee the worker escaped an ancestor Job that forbids
        breakaway (nested jobs can still contain the child). Some host jobs
        reject breakaway outright (ERROR_ACCESS_DENIED); we then retry without
        that flag and record ``worker_job_breakaway: false``. POSIX uses
        ``start_new_session`` and reports breakaway as False.
        """
        normalized_job = os.path.normpath(os.path.abspath(os.path.expanduser(str(job_path))))
        command = [sys.executable, str(Path(__file__).resolve()), "--run-turn-file", normalized_job]
        env = self._subprocess_env()
        env["DSH_BRIDGE_CODEX_HOME"] = os.path.normpath(
            os.path.abspath(os.path.expanduser(str(self.codex_home)))
        )
        if self._codex_bin is not None:
            env["DSH_BRIDGE_CODEX_BIN"] = self._codex_bin
        options: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
            "env": env,
        }
        if os.name == "nt":
            base_flags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            )
            breakaway_flag = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
            try:
                process = subprocess.Popen(command, creationflags=base_flags | breakaway_flag, **options)
                breakaway = True
            except OSError as error:
                # Host job policy denied breakaway: retry without it and be
                # explicit in state that the worker stays in the host job.
                if getattr(error, "winerror", None) not in (None, 5, 87):
                    raise
                process = subprocess.Popen(command, creationflags=base_flags, **options)
                breakaway = False
        else:  # pragma: no cover - exercised on POSIX hosts
            options["start_new_session"] = True
            process = subprocess.Popen(command, **options)
            breakaway = False
        _retain_detached_worker(process)
        return process, breakaway

    @staticmethod
    def _turn_is_stale(turn: Mapping[str, Any], stale_after_sec: float) -> bool:
        """Legacy records without a worker_pid become recoverable after a grace period."""
        if turn.get("worker_pid") is not None:
            return False
        started = _as_int(turn.get("started_at"))
        # Unknown or non-epoch sentinel timestamps are not proof of staleness;
        # leave those records alone rather than risk killing a live legacy turn.
        if started is None or started < 1_000_000_000_000:
            return False
        return (_now_ms() - started) >= int(stale_after_sec * 1000)

    @staticmethod
    def _has_worker_pid(turn: Mapping[str, Any]) -> bool:
        pid = turn.get("worker_pid")
        return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0

    def _turn_is_dead(self, turn: Mapping[str, Any]) -> bool:
        # Daemon-owned turns have no local worker/codex pid: liveness is decided by
        # polling GET /turns/{turn_id} (see _sync_daemon_turn), never by stale-local heuristics.
        if turn.get("via_daemon") is True:
            return False
        # A live codex child keeps the turn alive even if the worker PID has
        # exited (or was reused); permission-uncertain probes count as alive.
        codex_pid = turn.get("codex_pid")
        if isinstance(codex_pid, int) and not isinstance(codex_pid, bool) and codex_pid > 0:
            try:
                if _is_pid_alive(codex_pid):
                    stored_codex = _as_int(turn.get("codex_create_time"))
                    current_codex = _process_create_time(codex_pid)
                    if stored_codex is None or stored_codex <= 0 or current_codex is None or current_codex == stored_codex:
                        return False
            except (PermissionError, OSError):
                # Uncertain codex liveness: never reclaim this turn.
                return False
            except Exception:
                return False
        if not self._has_worker_pid(turn):
            return self._turn_is_stale(turn, self._stale_after_sec)
        pid = turn.get("worker_pid")
        try:
            if not _is_pid_alive(pid):
                return True
        except PermissionError:
            # Permission denied is not proof of exit; keep the turn running.
            return False
        except OSError:
            # Any other probe failure is uncertain; never risk killing a live turn.
            return False
        # The PID is alive; compare its creation time to detect PID reuse.
        stored = _as_int(turn.get("worker_create_time"))
        if stored is not None and stored > 0:
            current = _process_create_time(pid)
            if current is not None and current != stored:
                # Same numeric PID now belongs to a different process: the
                # original worker is gone.
                return True
        return False

    def _reclaim_if_dead(
        self,
        state: dict[str, Any],
        session_id: str,
        *,
        include_legacy: bool = True,
        origin_locks_held: bool = False,
    ) -> bool:
        """Atomically fail a starting/running turn whose worker has exited.

        Must be called inside ``_state_transaction``. The liveness probe runs
        under the state lock; afterwards the persisted record is re-read and
        its turn_id re-checked so a freshly started turn is never reclaimed.
        """
        turn = state["last_turn"].get(session_id)
        if not isinstance(turn, dict) or turn.get("status") not in ("starting", "running"):
            return False
        turn_id = turn.get("turn_id")
        if not include_legacy and not self._has_worker_pid(turn):
            return False
        if not self._has_worker_pid(turn) and not origin_locks_held:
            # A promoted legacy turn may still be owned under its origin
            # placeholder lock; if that lock is held, never reclaim here.
            origin = turn.get("origin_session_id")
            if isinstance(origin, str) and origin and origin != session_id:
                origin_lock = self._session_reservation(origin)
                if not origin_lock.acquire():
                    return False
                origin_lock.release()
        if not self._turn_is_dead(turn):
            return False
        fresh = self._read_state()
        fresh_turn = fresh["last_turn"].get(session_id)
        if (
            not isinstance(fresh_turn, Mapping)
            or fresh_turn.get("turn_id") != turn_id
            or fresh_turn.get("status") not in ("starting", "running")
        ):
            # Another turn replaced the probed record; keep the fresh state.
            state.clear()
            state.update(fresh)
            return False
        has_pid = self._has_worker_pid(turn)
        turn["status"] = "failed"
        turn["error"] = "WORKER_EXITED_UNEXPECTEDLY" if has_pid else "ORPHAN_RUNNING_RECOVERED"
        turn["finished_at"] = _now_ms()
        if not has_pid:
            turn["recovered"] = True
        if isinstance(turn_id, str) and turn_id:
            self._remove_job_file(turn_id)
        return True

    def _reclaim_dead_turn(
        self,
        session_id: str,
        *,
        include_legacy: bool = True,
        deadline: float | None = None,
        lock_timeout: float | None = None,
    ) -> bool:
        """Reclaim a dead turn after acquiring the session reservation.

        Legacy records without worker_pid must hold the session reservation to
        prove no live worker is running. A caller budget of zero performs one
        non-blocking attempt; state is only rewritten when something changed.
        """
        try:
            state = self._read_state()
            turn = state["last_turn"].get(session_id)
            if not isinstance(turn, Mapping) or turn.get("status") not in ("starting", "running"):
                return False
            if not include_legacy and not self._has_worker_pid(turn):
                return False
            # Legacy records without a worker pid may have been promoted from a
            # pending placeholder; both the current and origin session locks
            # must be free to prove no live worker still owns the turn.
            lock_ids = [session_id]
            if not self._has_worker_pid(turn):
                origin = turn.get("origin_session_id")
                if isinstance(origin, str) and origin and origin != session_id:
                    lock_ids.append(origin)
            reservations: list[_SessionReservation] = []
            try:
                for lock_id in lock_ids:
                    candidate = self._session_reservation(lock_id)
                    acquired = candidate.acquire()
                    if not acquired:
                        if deadline is None:
                            return False
                        while not acquired and time.monotonic() < deadline:
                            time.sleep(0.01)
                            acquired = candidate.acquire()
                    if not acquired:
                        # A session lock is still held: a live worker owns this turn.
                        return False
                    reservations.append(candidate)
                # Budget the state-lock wait from the caller's remaining
                # deadline measured only after every session lock is held.
                state_lock_timeout = lock_timeout
                if state_lock_timeout is None:
                    if deadline is None:
                        state_lock_timeout = STATE_LOCK_TIMEOUT_SEC
                    else:
                        state_lock_timeout = max(0.0, deadline - self._clock())
                elif deadline is not None:
                    state_lock_timeout = min(state_lock_timeout, max(0.0, deadline - self._clock()))
                try:
                    self.codex_home.mkdir(parents=True, exist_ok=True)
                    with _exclusive_lock(
                        self._state_lock_path,
                        f"state:{self._home_key}",
                        max(0.0, state_lock_timeout),
                    ):
                        current = self._read_state()
                        changed = self._reclaim_if_dead(
                            current,
                            session_id,
                            include_legacy=include_legacy,
                            origin_locks_held=True,
                        )
                        if changed:
                            self._write_state(current)
                        return changed
                except TimeoutError:
                    # State lock busy: do not wait or write; caller retries.
                    return False
            finally:
                for held in reversed(reservations):
                    held.release()
        except (CodexBridgeError, TimeoutError, OSError):
            # Lock contention is transient; callers must never misreport a
            # possibly live turn as failed just because inspection failed.
            return False

    def _claim_worker_turn(self, session_id: str, turn_id: str) -> str:
        """Atomically claim a starting turn for this worker process.

        Returns ``"claimed"`` when this worker now owns the turn, ``"duplicate"``
        when another live PID already claimed it, or ``"inactive"`` when the
        turn was canceled/replaced/mismatched.
        """
        own_pid = os.getpid()
        with self._state_transaction() as state:
            turn = state["last_turn"].get(session_id)
            if not isinstance(turn, dict) or turn.get("status") not in ("starting", "running"):
                return "inactive"
            if turn.get("turn_id") != turn_id:
                return "inactive"
            status = turn.get("status")
            pid = turn.get("worker_pid")
            if status == "running":
                if turn.get("worker_claimed") is True:
                    # Already claimed (even if worker_pid equals our own PID):
                    # a second claim attempt must never execute the turn twice.
                    return "duplicate"
                if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                    if pid == own_pid:
                        # First claim of a running turn already stamped with our
                        # PID: record ownership atomically before returning.
                        turn["worker_claimed"] = True
                        return "claimed"
                    return "duplicate"
                # running without a pid is inconsistent; treat as inactive.
                return "inactive"
            if pid is not None and pid != own_pid:
                return "duplicate"
            if turn.get("worker_claimed") is True:
                return "duplicate"
            if status == "starting":
                turn["status"] = "running"
                turn["worker_pid"] = own_pid
                turn["worker_create_time"] = _process_create_time(own_pid)
            turn["worker_claimed"] = True
            return "claimed"

    def _worker_holds_claim(self, session_id: str, turn_id: str) -> bool:
        """True only if this process provably owns the active turn claim."""
        try:
            state = self._read_state()
        except CodexBridgeError:
            return False
        turn = state["last_turn"].get(session_id)
        return (
            isinstance(turn, Mapping)
            and turn.get("turn_id") == turn_id
            and turn.get("status") == "running"
            and turn.get("worker_pid") == os.getpid()
            and turn.get("worker_claimed") is True
        )

    def _build_worker_command(
        self,
        session_id: str,
        turn_id: str,
        turn: Mapping[str, Any],
        *,
        provider_override: str | None = None,
    ) -> tuple[list[str], str, bool]:
        """Rebuild the codex argv from committed turn state (never trust job args)."""
        codex_bin = self._require_codex_bin()
        is_new = session_id.startswith(PENDING_PREFIX)
        workspace = _safe_text(turn.get("workspace"))
        model = turn.get("model")
        reasoning_effort = turn.get("reasoning_effort")
        sandbox_mode = turn.get("sandbox_mode")
        provider = provider_override if provider_override is not None else turn.get("provider")
        model = model if isinstance(model, str) and model else None
        reasoning_effort = reasoning_effort if isinstance(reasoning_effort, str) and reasoning_effort else None
        sandbox_mode = sandbox_mode if isinstance(sandbox_mode, str) and sandbox_mode in SANDBOX_MODES else None
        provider = provider if isinstance(provider, str) and provider.strip() else None
        if is_new and (not workspace or not Path(workspace).is_dir()):
            raise CodexBridgeError("WORKSPACE_NOT_FOUND", f"Workspace directory not found: {workspace}")
        output_path = self._output_path(turn_id)
        args = self._build_command(
            codex_bin, session_id, is_new, workspace, sandbox_mode, model, reasoning_effort, output_path,
            provider=provider,
        )
        return args, workspace, is_new

    def _read_job(self, turn_id: str) -> dict[str, Any]:
        """Read and validate a job bound to ``turn_id`` inside bridge-turns."""
        if not _is_valid_turn_id(turn_id):
            raise CodexBridgeError("INVALID_REQUEST", "turn_id must be a canonical UUID.")
        turns = self._turns_dir()
        if _is_link_or_reparse(turns):
            raise CodexBridgeError("INVALID_REQUEST", "bridge-turns must not be a link or reparse point.")
        job_path = turns / f"{turn_id}.job.json"
        if _is_link_or_reparse(job_path):
            raise CodexBridgeError("INVALID_REQUEST", "Worker job file must not be a link or reparse point.")
        try:
            raw = json.loads(job_path.read_text(encoding="utf-8"))
        except FileNotFoundError as error:
            raise CodexBridgeError("WORKER_JOB_MISSING", "Worker job file is missing.") from error
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise CodexBridgeError("WORKER_JOB_INVALID", f"Unable to read worker job file: {type(error).__name__}") from error
        if not isinstance(raw, Mapping):
            raise CodexBridgeError("WORKER_JOB_INVALID", "Worker job file is not a JSON object.")
        if raw.get("turn_id") != turn_id:
            raise CodexBridgeError("WORKER_JOB_INVALID", "Worker job turn_id does not match the requested turn.")
        if "output_path" in raw and raw.get("output_path") != str(self._output_path(turn_id)):
            raise CodexBridgeError("WORKER_JOB_INVALID", "Worker job contains an unexpected output_path.")
        if "args" in raw:
            raise CodexBridgeError("WORKER_JOB_INVALID", "Worker job must not carry prebuilt codex arguments.")
        session_id = raw.get("session_id")
        prompt = raw.get("prompt")
        if not isinstance(session_id, str) or not session_id or not isinstance(prompt, str):
            raise CodexBridgeError("WORKER_JOB_INVALID", "Worker job is missing session_id or prompt.")
        return {
            "turn_id": turn_id,
            "session_id": session_id,
            "prompt": prompt,
            "job_path": job_path,
        }

    def _settle_job_session_mismatch(self, turn_id: str, job_session_id: str, detail: str) -> bool:
        """Fail a starting turn whose committed session differs from the job."""
        if not _is_valid_turn_id(turn_id):
            return False
        if not isinstance(job_session_id, str) or not job_session_id:
            return False
        own_pid = os.getpid()
        try:
            with self._state_transaction() as state:
                for turn in state["last_turn"].values():
                    if (
                        isinstance(turn, dict)
                        and turn.get("turn_id") == turn_id
                        and turn.get("status") == "starting"
                        and turn.get("worker_pid") in (None, 0, own_pid)
                        and not turn.get("worker_claimed")
                        and job_session_id
                    ):
                        turn["status"] = "failed"
                        turn["finished_at"] = _now_ms()
                        turn["error"] = detail
                        turn["returncode"] = None
                        return True
        except CodexBridgeError:
            # State lock contention: leave settlement to the next liveness probe.
            return False
        return False

    # ----- persistent bridge state -----------------------------------------

    def _read_state(self) -> dict[str, Any]:
        try:
            text = self.state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return _default_state()
        except (OSError, UnicodeError) as error:
            raise CodexBridgeError("STATE_READ_FAILED", f"Unable to read bridge state: {error}") from error
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as error:
            raise CodexBridgeError("STATE_CORRUPT", "Bridge state is not valid JSON.") from error
        return _normalize_state(raw)

    def _write_state(self, state: Mapping[str, Any]) -> None:
        self.codex_home.mkdir(parents=True, exist_ok=True)
        descriptor, temp_name = tempfile.mkstemp(prefix=".commander-bridge-", suffix=".tmp", dir=str(self.codex_home))
        temp_path = Path(temp_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(state, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            for attempt in range(10):
                try:
                    os.replace(temp_path, self.state_path)
                    break
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.01)
        except OSError as error:
            with contextlib.suppress(OSError):
                temp_path.unlink()
            raise CodexBridgeError("STATE_WRITE_FAILED", f"Unable to write bridge state: {error}") from error

    @contextlib.contextmanager
    def _state_transaction(self) -> Iterator[dict[str, Any]]:
        self.codex_home.mkdir(parents=True, exist_ok=True)
        try:
            with _exclusive_lock(self._state_lock_path, f"state:{self._home_key}", STATE_LOCK_TIMEOUT_SEC):
                state = self._read_state()
                yield state
                self._write_state(state)
        except TimeoutError as error:
            raise CodexBridgeError("STATE_BUSY", "Timed out waiting for the bridge state lock.") from error

    def _session_reservation(self, session_id: str) -> _SessionReservation:
        return _SessionReservation(self.codex_home, self._home_key, session_id)

    @staticmethod
    def _is_archived(state: Mapping[str, Any], session_id: str) -> bool:
        archived = state.get("archived_sessions")
        record = archived.get(session_id) if isinstance(archived, Mapping) else None
        if record is True or (isinstance(record, Mapping) and record.get("archived") is True):
            return True
        pending = state.get("pending_sessions", {}).get(session_id)
        return isinstance(pending, Mapping) and pending.get("archived") is True

    @staticmethod
    def _managed_session_ids(state: Mapping[str, Any]) -> list[str]:
        """Ids created or explicitly bound through the bridge, alias-resolved."""
        raw: list[Any] = []
        managed = state.get("managed_session_ids")
        if isinstance(managed, list):
            raw.extend(managed)
        pending = state.get("pending_sessions")
        if isinstance(pending, Mapping):
            raw.extend(pending.keys())
        raw.append(state.get("default_session_id"))
        result: list[str] = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                continue
            resolved = _resolve_alias(state, item.strip())
            if resolved not in result:
                result.append(resolved)
        return result

    @staticmethod
    def _mark_managed(state: dict[str, Any], session_id: str) -> None:
        managed = state["managed_session_ids"]
        if session_id not in managed:
            managed.append(session_id)

    @staticmethod
    def _forget_managed(state: dict[str, Any], session_id: str) -> None:
        state["managed_session_ids"] = [
            value for value in state["managed_session_ids"] if value != session_id
        ]
        for key in ("pending_sessions", "last_turn", "session_models", "archived_sessions"):
            state[key].pop(session_id, None)
        for alias, target in list(state["aliases"].items()):
            if target == session_id:
                state["aliases"].pop(alias, None)

    # ----- read-only Codex state DB ----------------------------------------

    def _query_db(self, callback: Callable[[sqlite3.Connection], Any]) -> Any:
        db_path = self.codex_home / CODEX_DB_NAME
        if not db_path.is_file():
            raise FileNotFoundError(str(db_path))
        wal_path = Path(str(db_path) + "-wal")
        journal_path = Path(str(db_path) + "-journal")
        if not wal_path.exists() and not journal_path.exists():
            uri = db_path.resolve().as_uri() + "?mode=ro&immutable=1"
            connection = sqlite3.connect(uri, uri=True, timeout=2.0)
            try:
                return callback(connection)
            finally:
                connection.close()
        # A live WAL cannot be read through immutable=1, and mode=ro on the real
        # file would create/update the -shm sidecar. Query a private snapshot.
        with tempfile.TemporaryDirectory(prefix="codex-bridge-ro-") as temporary:
            copy_path = Path(temporary) / db_path.name
            shutil.copyfile(db_path, copy_path)
            if wal_path.exists():
                shutil.copyfile(wal_path, Path(str(copy_path) + "-wal"))
            if journal_path.exists():
                shutil.copyfile(journal_path, Path(str(copy_path) + "-journal"))
            uri = copy_path.resolve().as_uri() + "?mode=ro"
            try:
                connection = sqlite3.connect(uri, uri=True, timeout=2.0)
                try:
                    return callback(connection)
                finally:
                    connection.close()
            except sqlite3.OperationalError:
                # A hot rollback journal needs recovery, which read-only cannot
                # do; the copy is private, so recovering it is safe.
                connection = sqlite3.connect(copy_path, timeout=2.0)
                try:
                    return callback(connection)
                finally:
                    connection.close()

    @staticmethod
    def _select_threads(connection: sqlite3.Connection, only_id: str | None = None) -> list[dict[str, Any]]:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'threads'"
        ).fetchone()
        if not exists:
            return []
        columns = {row[1] for row in connection.execute("PRAGMA table_info(threads)")}
        wanted = (
            "id", "cwd", "title", "name", "model_provider", "model", "reasoning_effort",
            "sandbox_policy", "tokens_used", "updated_at_ms", "updated_at", "archived",
            "preview", "first_user_message",
        )
        selected = [name for name in wanted if name in columns]
        if "id" not in selected:
            return []
        sql = "SELECT " + ", ".join('"' + name.replace('"', '""') + '"' for name in selected) + " FROM threads"
        params: tuple[Any, ...] = ()
        if only_id is not None:
            sql += " WHERE id = ?"
            params = (only_id,)
        cursor = connection.execute(sql, params)
        names = [description[0] for description in cursor.description]
        rows = []
        for values in cursor.fetchall():
            row = dict(zip(names, values))
            archived = row.get("archived")
            if archived not in (None, 0, False, "", "0"):
                continue
            if not isinstance(row.get("id"), str) or not row["id"]:
                continue
            rows.append(row)
        return rows

    def _read_thread_rows(self, only_id: str | None = None) -> list[dict[str, Any]]:
        try:
            return self._query_db(lambda connection: self._select_threads(connection, only_id))
        except FileNotFoundError:
            return []
        except sqlite3.Error as error:
            raise CodexBridgeError("DB_UNREADABLE", f"Unable to read {CODEX_DB_NAME}: {error}") from error

    def _find_db_row(self, session_id: str) -> dict[str, Any] | None:
        rows = self._read_thread_rows(session_id)
        return rows[0] if rows else None

    def _db_readable(self) -> bool:
        try:
            self._query_db(lambda connection: connection.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone())
            return True
        except (OSError, sqlite3.Error):
            return False

    # ----- models -----------------------------------------------------------

    def _read_config(self) -> dict[str, str]:
        path = self.codex_home / "config.toml"
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, UnicodeError, tomllib.TOMLDecodeError):
            return {}
        allowed: dict[str, str] = {}
        for key in _MODEL_CONFIG_KEYS:
            if key in raw and isinstance(raw[key], str):
                allowed[key] = raw[key]
        return allowed

    @staticmethod
    def _models_from_catalog(path: Path, config: Mapping[str, str]) -> list[dict[str, Any]] | None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
        if not isinstance(raw, Mapping) or not isinstance(raw.get("models"), list):
            return None
        default_id = config.get("model")
        default_provider = config.get("model_provider")
        config_effort = config.get("model_reasoning_effort")
        models: list[dict[str, Any]] = []
        for entry in raw["models"]:
            if not isinstance(entry, Mapping):
                continue
            model_id = entry.get("slug")
            if not isinstance(model_id, str) or not model_id.strip():
                model_id = entry.get("id")
            if not isinstance(model_id, str) or not model_id.strip():
                continue
            provider = entry.get("provider")
            if not isinstance(provider, str) or not provider:
                provider = entry.get("model_provider")
            if not isinstance(provider, str) or not provider:
                provider = default_provider if isinstance(default_provider, str) and default_provider else "codex"
            display_name = entry.get("display_name")
            if not isinstance(display_name, str) or not display_name.strip():
                display_name = entry.get("name")
            if not isinstance(display_name, str) or not display_name.strip():
                display_name = model_id
            efforts: list[dict[str, Any]] = []
            seen: set[str] = set()
            raw_levels = entry.get("supported_reasoning_levels")
            if not isinstance(raw_levels, list):
                raw_levels = entry.get("reasoning_efforts")
            if isinstance(raw_levels, list):
                for level in raw_levels:
                    if isinstance(level, str):
                        effort, name, description = level, level.capitalize(), None
                    elif isinstance(level, Mapping):
                        candidate = level.get("effort")
                        if not isinstance(candidate, str) or not candidate:
                            candidate = level.get("id")
                        if not isinstance(candidate, str) or not candidate:
                            continue
                        effort = candidate
                        name_value = level.get("name")
                        if not isinstance(name_value, str) or not name_value:
                            name_value = level.get("display_name")
                        name = name_value if isinstance(name_value, str) and name_value else effort.capitalize()
                        description_value = level.get("description")
                        description = description_value if isinstance(description_value, str) else None
                    else:
                        continue
                    if effort in seen:
                        continue
                    seen.add(effort)
                    item: dict[str, Any] = {"id": effort, "name": name}
                    if description:
                        item["description"] = description
                    efforts.append(item)
            default_effort = entry.get("default_reasoning_level")
            default_effort = default_effort if isinstance(default_effort, str) and default_effort else None
            is_default = bool(default_id) and model_id == default_id and (
                not default_provider or provider == default_provider
            )
            if is_default and isinstance(config_effort, str) and config_effort:
                if config_effort in seen:
                    default_effort = config_effort
                else:
                    efforts.append({"id": config_effort, "name": config_effort.capitalize()})
                    seen.add(config_effort)
                    default_effort = config_effort
            if default_effort and default_effort not in seen:
                efforts.append({"id": default_effort, "name": default_effort.capitalize()})
            models.append(
                {
                    "id": model_id,
                    "name": display_name,
                    "provider": provider,
                    "provider_name": provider,
                    "reasoning_efforts": efforts,
                    "default_reasoning_effort": default_effort,
                    "is_default": is_default,
                }
            )
        return models

    def list_models(self) -> list[dict[str, Any]]:
        config = self._read_config()
        models: list[dict[str, Any]] | None = None
        configured = config.get("model_catalog_json")
        if isinstance(configured, str) and configured.strip():
            path = Path(configured).expanduser()
            if not path.is_absolute():
                path = self.codex_home / path
            if path.is_file():
                models = self._models_from_catalog(path, config)
        if models is None:
            models = []
            directory = self.codex_home / "model-catalogs"
            if directory.is_dir():
                for path in sorted(directory.glob("*.json")):
                    found = self._models_from_catalog(path, config)
                    if found:
                        models.extend(found)
        unique: list[dict[str, Any]] = []
        seen_models: set[tuple[str, str]] = set()
        for model in models:
            key = (model["id"], model["provider"])
            if key not in seen_models:
                seen_models.add(key)
                unique.append(model)
        return unique

    @staticmethod
    def _validate_model(
        models: list[dict[str, Any]],
        model: Any,
        provider: Any,
        reasoning_effort: Any,
    ) -> dict[str, Any]:
        if not isinstance(model, str) or not model.strip():
            raise CodexBridgeError("INVALID_REQUEST", "model must be a non-empty string.")
        if provider is not None and not isinstance(provider, str):
            raise CodexBridgeError("INVALID_REQUEST", "provider must be a string.")
        if reasoning_effort is not None and not isinstance(reasoning_effort, str):
            raise CodexBridgeError("INVALID_REQUEST", "reasoning_effort must be a string.")
        candidates = [entry for entry in models if entry.get("id") == model]
        if provider:
            candidates = [entry for entry in candidates if entry.get("provider") == provider]
        if not candidates:
            raise CodexBridgeError("MODEL_NOT_FOUND", f"Model '{model}' is not in the live Codex catalog.")
        if provider is None and len(candidates) > 1:
            raise CodexBridgeError(
                "MODEL_AMBIGUOUS",
                f"Model '{model}' appears under multiple providers; pass provider to disambiguate.",
            )
        chosen = candidates[0]
        if reasoning_effort is not None:
            efforts = {item.get("id") for item in chosen.get("reasoning_efforts", [])}
            if reasoning_effort not in efforts:
                raise CodexBridgeError(
                    "REASONING_EFFORT_NOT_SUPPORTED",
                    f"Reasoning effort '{reasoning_effort}' is not supported by model '{model}'.",
                )
        return chosen

    @staticmethod
    def _preferred_provider(models: list[dict[str, Any]], model: Any, provider: Any, primary: str) -> Any:
        """When provider is omitted, lock the persisted primary if it offers the model."""
        if provider is None and any(item.get("id") == model and item.get("provider") == primary for item in models):
            return primary
        return provider

    # ----- binding and lifecycle -------------------------------------------

    def get_binding(self) -> dict[str, Any]:
        state = self._read_state()
        return {
            "ok": True,
            "default_workspace": state.get("default_workspace"),
            "default_session_id": state.get("default_session_id"),
        }

    # ----- provider policy (channel-neutral) --------------------------------

    def _available_providers(self) -> set[str]:
        return {
            item["provider"]
            for item in self.list_models()
            if isinstance(item.get("provider"), str) and item["provider"].strip()
        }

    def get_provider_policy(self) -> dict[str, Any]:
        policy = self._read_state()["provider_policy"]
        return {
            "ok": True,
            "primary_provider": policy["primary_provider"],
            "fallback_provider": policy["fallback_provider"],
        }

    def set_provider_policy(
        self,
        primary_provider: Any = None,
        fallback_provider: Any = _UNSET,
        clear_fallback: bool = False,
    ) -> dict[str, Any]:
        """Persist the primary / optional fallback provider after live catalog validation."""
        if not isinstance(clear_fallback, bool):
            raise CodexBridgeError("INVALID_REQUEST", "clear_fallback must be a boolean.")
        state = self._read_state()
        policy = state["provider_policy"]
        providers = self._available_providers()
        if primary_provider is None:
            primary = policy["primary_provider"]
        else:
            if not isinstance(primary_provider, str) or not primary_provider.strip():
                raise CodexBridgeError("INVALID_REQUEST", "primary_provider must be a non-empty string.")
            primary = primary_provider.strip()
            if primary not in providers:
                raise CodexBridgeError(
                    "INVALID_REQUEST",
                    f"primary_provider '{primary}' is not an available provider in the live Codex catalog.",
                )
        if clear_fallback:
            fallback: str | None = None
        elif fallback_provider is _UNSET:
            fallback = policy["fallback_provider"]
        elif fallback_provider is None:
            fallback = None
        elif isinstance(fallback_provider, str):
            candidate = fallback_provider.strip()
            if not candidate:
                fallback = None
            else:
                if candidate not in providers:
                    raise CodexBridgeError(
                        "INVALID_REQUEST",
                        f"fallback_provider '{candidate}' is not an available provider in the live Codex catalog.",
                    )
                fallback = candidate
        else:
            raise CodexBridgeError("INVALID_REQUEST", "fallback_provider must be a non-empty string or null.")
        if fallback is not None and fallback == primary:
            raise CodexBridgeError("INVALID_REQUEST", "fallback_provider must differ from primary_provider.")
        with self._state_transaction() as current:
            current["provider_policy"] = {"primary_provider": primary, "fallback_provider": fallback}
        return {"ok": True, "primary_provider": primary, "fallback_provider": fallback}

    def bind_session(self, session_id: str | None, workspace: str | None = None) -> dict[str, Any]:
        if session_id is None:
            if workspace is not None:
                raise CodexBridgeError("INVALID_REQUEST", "workspace cannot be supplied while unbinding.")
            with self._state_transaction() as state:
                state["default_workspace"] = None
                state["default_session_id"] = None
            return self.get_binding()
        if not isinstance(session_id, str) or not session_id.strip():
            raise CodexBridgeError("INVALID_REQUEST", "session_id must be a non-empty string or null.")
        requested = session_id.strip()
        with self._state_transaction() as state:
            session_id = _resolve_alias(state, requested)
            if session_id in state["deleted_sessions"]:
                raise CodexBridgeError("SESSION_NOT_FOUND", f"Session '{session_id}' was not found.")
            pending = state["pending_sessions"].get(session_id)
            row = None if isinstance(pending, Mapping) else self._find_db_row(session_id)
            if not isinstance(pending, Mapping) and row is None:
                raise CodexBridgeError("SESSION_NOT_FOUND", f"Session '{session_id}' was not found.")
            turn = state["last_turn"].get(session_id)
            if isinstance(turn, Mapping) and turn.get("status") == "deleting":
                raise CodexBridgeError("SESSION_BUSY", f"Session '{session_id}' is being deleted.")
            if isinstance(pending, Mapping) and isinstance(pending.get("workspace"), str) and pending["workspace"]:
                session_workspace = pending["workspace"]
            else:
                session_workspace = _safe_text(row.get("cwd")) if row is not None else ""
            if workspace is not None:
                if not isinstance(workspace, str) or not workspace.strip():
                    raise CodexBridgeError("INVALID_REQUEST", "workspace must be a non-empty string.")
                normalized = normalize_workspace_path(workspace)
                if session_workspace and workspace_key(normalized) != workspace_key(session_workspace):
                    raise CodexBridgeError("WORKSPACE_MISMATCH", "workspace does not match the session workspace.")
                binding_workspace = normalized if not session_workspace else normalize_workspace_path(session_workspace)
            else:
                binding_workspace = normalize_workspace_path(session_workspace) if session_workspace else None
            state["default_session_id"] = session_id
            state["default_workspace"] = binding_workspace
            self._mark_managed(state, session_id)
        return {
            "ok": True,
            "default_workspace": binding_workspace,
            "default_session_id": session_id,
        }

    def create_session(
        self,
        workspace: str,
        title: str,
        model: str | None = None,
        provider: str | None = None,
        reasoning_effort: str | None = None,
        sandbox_mode: str = DEFAULT_SANDBOX_MODE,
        bind: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(workspace, str) or not workspace.strip():
            raise CodexBridgeError("WORKSPACE_NOT_FOUND", "workspace must be an existing local directory.")
        path = Path(workspace).expanduser()
        try:
            if not path.is_dir():
                raise CodexBridgeError("WORKSPACE_NOT_FOUND", f"Workspace directory not found: {workspace}")
            resolved_workspace = normalize_workspace_path(str(path.resolve()))
        except OSError as error:
            raise CodexBridgeError("WORKSPACE_NOT_FOUND", f"Workspace directory is unavailable: {workspace}") from error
        if not isinstance(title, str) or not any(ch.isprintable() and not ch.isspace() for ch in title):
            raise CodexBridgeError("INVALID_TITLE", "title must contain at least one visible character.")
        title = title.strip()
        if sandbox_mode not in SANDBOX_MODES:
            raise CodexBridgeError(
                "INVALID_REQUEST",
                "sandbox_mode must be one of: " + ", ".join(SANDBOX_MODES),
            )
        if (provider is not None or reasoning_effort is not None) and model is None:
            raise CodexBridgeError("INVALID_REQUEST", "provider/reasoning_effort require model.")
        effective_provider = provider
        if model is not None:
            models = self.list_models()
            primary = self._read_state()["provider_policy"]["primary_provider"] if provider is None else None
            provider = self._preferred_provider(models, model, provider, primary) if primary else provider
            chosen = self._validate_model(models, model, provider, reasoning_effort)
            effective_provider = provider if provider is not None else chosen.get("provider")
        now = _now_ms()
        session_id = PENDING_PREFIX + str(uuid.uuid4())
        with self._state_transaction() as state:
            state["pending_sessions"][session_id] = {
                "session_id": session_id,
                "title": title,
                "workspace": resolved_workspace,
                "model": model,
                "provider": effective_provider,
                "reasoning_effort": reasoning_effort,
                "sandbox_mode": sandbox_mode,
                "created_at": now,
                "updated_at": now,
            }
            if bind:
                state["default_workspace"] = resolved_workspace
                state["default_session_id"] = session_id
            self._mark_managed(state, session_id)
        result = {
            "ok": True,
            "session_id": session_id,
            "title": title,
            "workspace": resolved_workspace,
            "status": "idle",
            "model": model,
            "model_provider": effective_provider,
            "reasoning_effort": reasoning_effort,
            "sandbox_mode": sandbox_mode,
            "bound": bool(bind),
        }
        if bind:
            result["default_workspace"] = resolved_workspace
            result["default_session_id"] = session_id
        return result

    def set_session_model(
        self,
        session_id: str | None = None,
        model: str | None = None,
        provider: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(model, str) or not model.strip():
            raise CodexBridgeError("INVALID_REQUEST", "model must be a non-empty string.")
        state = self._read_state()
        if session_id is None:
            bound = state.get("default_session_id")
            if not isinstance(bound, str) or not bound:
                raise CodexBridgeError("NO_BOUND_SESSION", "No default session is bound.")
            session_id = bound
        if not isinstance(session_id, str) or not session_id.strip():
            raise CodexBridgeError("INVALID_REQUEST", "session_id must be a non-empty string.")
        session_id = _resolve_alias(state, session_id.strip())
        if session_id in state["deleted_sessions"]:
            raise CodexBridgeError("SESSION_NOT_FOUND", f"Session '{session_id}' was not found.")
        if session_id not in state["pending_sessions"] and self._find_db_row(session_id) is None:
            raise CodexBridgeError("SESSION_NOT_FOUND", f"Session '{session_id}' was not found.")
        reservation = self._session_reservation(session_id)
        if not reservation.acquire():
            raise CodexBridgeError("SESSION_BUSY", f"Session '{session_id}' is busy.")
        try:
            models = self.list_models()
            if provider is None:
                provider = self._preferred_provider(models, model, provider, state["provider_policy"]["primary_provider"])
            chosen = self._validate_model(models, model, provider, reasoning_effort)
            effective_provider = provider if provider is not None else chosen.get("provider")
            with self._state_transaction() as current:
                session_id = _resolve_alias(current, session_id)
                if session_id in current["deleted_sessions"]:
                    raise CodexBridgeError("SESSION_NOT_FOUND", f"Session '{session_id}' was not found.")
                turn = current["last_turn"].get(session_id)
                if isinstance(turn, Mapping) and turn.get("status") in ("starting", "running"):
                    self._reclaim_if_dead(current, session_id)
                    turn = current["last_turn"].get(session_id)
                if isinstance(turn, Mapping) and turn.get("status") in ("starting", "running", "deleting"):
                    raise CodexBridgeError("SESSION_BUSY", f"Session '{session_id}' is busy.")
                pending = current["pending_sessions"].get(session_id)
                if isinstance(pending, dict):
                    pending["model"] = model
                    pending["provider"] = effective_provider
                    pending["reasoning_effort"] = reasoning_effort
                else:
                    current["session_models"][session_id] = {
                        "model": model,
                        "provider": effective_provider,
                        "reasoning_effort": reasoning_effort,
                    }
        finally:
            reservation.release()
        return {
            "ok": True,
            "session_id": session_id,
            "model": model,
            "model_provider": effective_provider,
            "reasoning_effort": reasoning_effort,
        }

    # ----- send / wait ------------------------------------------------------

    @staticmethod
    def _wait_limit(timeout_sec: Any) -> float:
        if isinstance(timeout_sec, bool):
            raise CodexBridgeError("INVALID_REQUEST", "timeout_sec must be a number.")
        try:
            value = float(timeout_sec)
        except (TypeError, ValueError) as error:
            raise CodexBridgeError("INVALID_REQUEST", "timeout_sec must be a number.") from error
        if not math.isfinite(value):
            raise CodexBridgeError("INVALID_REQUEST", "timeout_sec must be finite.")
        return max(0.0, min(value, MAX_TOOL_WAIT_TIMEOUT_SEC))

    @staticmethod
    def _build_command(
        codex_bin: str,
        session_id: str,
        is_new: bool,
        workspace: str,
        sandbox_mode: str | None,
        model: str | None,
        reasoning_effort: str | None,
        output_path: Path,
        *,
        provider: str | None = None,
    ) -> list[str]:
        if is_new:
            args = [
                codex_bin, "exec", "-C", workspace, "--sandbox",
                sandbox_mode if sandbox_mode in SANDBOX_MODES else DEFAULT_SANDBOX_MODE,
                "--json", "-o", str(output_path),
            ]
        else:
            args = [codex_bin, "exec", "resume", session_id, "--json", "-o", str(output_path)]
        if isinstance(model, str) and model:
            args += ["-m", model]
        if isinstance(reasoning_effort, str) and reasoning_effort:
            args += ["-c", f'model_reasoning_effort="{reasoning_effort}"']
        if isinstance(provider, str) and provider and provider != "codex":
            args += ["-c", f'model_provider="{provider}"']
        if not is_new and sandbox_mode in SANDBOX_MODES:
            args += ["-c", f'sandbox_mode="{sandbox_mode}"']
        args.append("-")
        return args

    def send_task(
        self,
        prompt: str,
        session_id: str | None = None,
        wait: bool = False,
        timeout_sec: float = DEFAULT_TOOL_WAIT_TIMEOUT_SEC,
    ) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip():
            raise CodexBridgeError("INVALID_REQUEST", "prompt must be a non-empty string.")
        wait_limit = self._wait_limit(timeout_sec) if wait else 0.0
        state = self._read_state()
        if session_id is None:
            bound = state.get("default_session_id")
            if not isinstance(bound, str) or not bound:
                raise CodexBridgeError("NO_BOUND_SESSION", "No default session is bound.")
            session_id = bound
        elif not isinstance(session_id, str) or not session_id.strip():
            raise CodexBridgeError("INVALID_REQUEST", "session_id must be a non-empty string.")
        session_id = _resolve_alias(state, session_id.strip())
        if session_id in state["deleted_sessions"]:
            raise CodexBridgeError("SESSION_NOT_FOUND", f"Session '{session_id}' was not found.")
        pending = state["pending_sessions"].get(session_id)
        row = None if isinstance(pending, Mapping) else self._find_db_row(session_id)
        if not isinstance(pending, Mapping) and row is None:
            raise CodexBridgeError("SESSION_NOT_FOUND", f"Session '{session_id}' was not found.")
        is_new = session_id.startswith(PENDING_PREFIX)
        if is_new and not isinstance(pending, Mapping):
            raise CodexBridgeError("SESSION_NOT_FOUND", f"Pending session '{session_id}' was not found.")
        # A daemon-owned turn in last_turn must be reconciled with the daemon before
        # deciding busy/idle, otherwise a finished daemon turn would block forever or
        # a live one could be double-dispatched after the local stale grace period.
        current_turn = state["last_turn"].get(session_id)
        if (
            isinstance(current_turn, Mapping)
            and current_turn.get("status") in ("starting", "running")
            and current_turn.get("via_daemon") is True
        ):
            self._sync_daemon_turn(session_id, current_turn)
            state = self._read_state()
            if session_id in state["deleted_sessions"]:
                raise CodexBridgeError("SESSION_NOT_FOUND", f"Session '{session_id}' was not found.")
        if self._daemon_enabled():
            try:
                return self._send_task_via_daemon(
                    prompt, session_id, pending if isinstance(pending, Mapping) else None, row,
                    state, wait, wait_limit, timeout_sec,
                )
            except _DaemonDispatchUnavailable as unavailable:
                # Daemon not ready/rejected before acceptance: use the proven detached worker.
                self._last_daemon_fallback = type(unavailable.__cause__).__name__ if unavailable.__cause__ is not None else str(unavailable)
        codex_bin = self._require_codex_bin()
        turn_id = str(uuid.uuid4())
        # Derive and validate turn file paths BEFORE taking the session lock:
        # a path-validation failure must never leak the reservation.
        output_path = self._output_path(turn_id)
        job_path = self._job_path(turn_id)
        reservation = self._session_reservation(session_id)
        if not reservation.acquire():
            raise CodexBridgeError("SESSION_BUSY", f"Session '{session_id}' is busy.")
        try:
            # Phase 1: commit a visible "starting" record before writing any
            # job or spawning a worker. If this transaction fails, no worker
            # exists yet and nothing is executed.
            with self._state_transaction() as current:
                session_id = _resolve_alias(current, session_id)
                if session_id in current["deleted_sessions"]:
                    raise CodexBridgeError("SESSION_NOT_FOUND", f"Session '{session_id}' was not found.")
                turn = current["last_turn"].get(session_id)
                if isinstance(turn, Mapping) and turn.get("status") in ("starting", "running"):
                    self._reclaim_if_dead(current, session_id)
                    turn = current["last_turn"].get(session_id)
                if isinstance(turn, Mapping) and turn.get("status") in ("starting", "running", "deleting"):
                    raise CodexBridgeError("SESSION_BUSY", f"Session '{session_id}' is busy.")
                pending = current["pending_sessions"].get(session_id)
                row = None if isinstance(pending, Mapping) else self._find_db_row(session_id)
                if not isinstance(pending, Mapping) and row is None:
                    raise CodexBridgeError("SESSION_NOT_FOUND", f"Session '{session_id}' was not found.")
                is_new = session_id.startswith(PENDING_PREFIX)
                override = current["session_models"].get(session_id)
                override = override if isinstance(override, Mapping) else {}
                pending_data = pending if isinstance(pending, Mapping) else {}
                if is_new and not pending_data:
                    raise CodexBridgeError("SESSION_NOT_FOUND", f"Pending session '{session_id}' was not found.")
                def pick(name: str, row_key: str | None = None) -> str | None:
                    value = pending_data.get(name)
                    if isinstance(value, str) and value:
                        return value
                    if name in override:
                        value = override.get(name)
                        if isinstance(value, str) and value:
                            return value
                    if row is not None:
                        key = "sandbox_policy" if name == "sandbox_mode" else (row_key or name)
                        value = row.get(key)
                        if isinstance(value, str) and value:
                            return value
                    return None
                workspace = pick("workspace", "cwd") or ""
                model = pick("model")
                reasoning_effort = pick("reasoning_effort")
                sandbox_mode = pick("sandbox_mode")
                if is_new and (not workspace or not Path(workspace).is_dir()):
                    raise CodexBridgeError("WORKSPACE_NOT_FOUND", f"Workspace directory not found: {workspace}")
                self._turns_dir().mkdir(parents=True, exist_ok=True)
                if _is_link_or_reparse(output_path) or _is_link_or_reparse(job_path):
                    raise CodexBridgeError("INVALID_REQUEST", "Turn files must not be links or reparse points.")
                current["last_turn"][session_id] = {
                    "turn_id": turn_id,
                    "status": "starting",
                    "started_at": _now_ms(),
                    "finished_at": None,
                    "last_assistant_message": "",
                    "error": None,
                    "returncode": None,
                    "model": model,
                    "provider": pick("provider"),
                    "reasoning_effort": reasoning_effort,
                    "sandbox_mode": sandbox_mode,
                    "workspace": workspace,
                    "worker_pid": None,
                    "worker_started_at": None,
                    "worker_create_time": None,
                    "worker_job_breakaway": None,
                }
                if isinstance(pending, dict):
                    pending["updated_at"] = _now_ms()

            # Phase 2: write a credential-free job bound to this turn_id.
            job = {"version": 2, "turn_id": turn_id, "session_id": session_id, "prompt": prompt}
            try:
                self._write_job_file(job_path, job)
            except Exception as error:  # noqa: BLE001 - settle state on any write failure
                detail = _trim(f"Unable to write worker job: {error}", 500)
                self._settle_failed_turn(session_id, turn_id, detail)
                self._remove_job_file(turn_id)
                raise CodexBridgeError("INTERNAL_ERROR", detail) from error

            # Phase 3: spawn the detached worker and register its identity.
            process: Any = None
            worker_pid: int | None = None
            worker_create_time: int | None = None
            breakaway = False
            try:
                spawned = self._spawn_worker(job_path)
                if isinstance(spawned, tuple):
                    process, breakaway = spawned
                else:
                    process = spawned
                worker_pid = _as_int(getattr(process, "pid", None))
                if worker_pid is None or worker_pid <= 0:
                    raise OSError("worker process did not report a pid")
                worker_create_time = _process_create_time(worker_pid)
            except Exception as error:  # noqa: BLE001 - any spawn failure must settle state
                detail = _trim(f"Unable to start detached worker: {error}", 500)
                self._settle_failed_turn(session_id, turn_id, detail)
                self._remove_job_file(turn_id)
                raise CodexBridgeError("INTERNAL_ERROR", detail) from error

            # Phase 4: publish running + worker identity. If this fails or the
            # turn was canceled meanwhile, stop the child and clean up.
            published = False
            try:
                with self._state_transaction() as current:
                    turn = current["last_turn"].get(session_id)
                    if (
                        isinstance(turn, dict)
                        and turn.get("turn_id") == turn_id
                        and turn.get("status") == "starting"
                    ):
                        turn["status"] = "running"
                        turn["worker_pid"] = worker_pid
                        turn["worker_started_at"] = _now_ms()
                        turn["worker_create_time"] = worker_create_time
                        # True only means the breakaway flag was accepted at
                        # spawn; it does not prove escape from an ancestor
                        # Job that forbids breakaway (nested jobs still apply).
                        turn["worker_job_breakaway"] = bool(breakaway)
                        pending = current["pending_sessions"].get(session_id)
                        if isinstance(pending, dict):
                            pending["updated_at"] = _now_ms()
                        published = True
            except Exception as error:  # noqa: BLE001 - settle state on any publish failure
                detail = _trim(f"Unable to publish worker registration: {error}", 500)
                self._settle_failed_turn(session_id, turn_id, detail)
                self._remove_job_file(turn_id)
                self._stop_process(process)
                raise CodexBridgeError("INTERNAL_ERROR", detail) from error
            if not published:
                self._remove_job_file(turn_id)
                self._stop_process(process)
                raise CodexBridgeError("INTERNAL_ERROR", "Turn was canceled before worker registration completed.")
        finally:
            # The detached worker acquires its own reservation; holding ours
            # would deadlock it until this process exits.
            reservation.release()
        if wait:
            result = self.wait_session(session_id, wait_limit)
            result["turn_id"] = turn_id
            return result
        return {"ok": True, "session_id": session_id, "turn_id": turn_id, "status": "running"}

    def _send_task_via_daemon(
        self,
        prompt: str,
        session_id: str,
        pending: Mapping[str, Any] | None,
        row: Mapping[str, Any] | None,
        state: Mapping[str, Any],
        wait: bool,
        wait_limit: float,
        timeout_sec: float,
    ) -> dict[str, Any]:
        override = state["session_models"].get(session_id)
        override = override if isinstance(override, Mapping) else {}
        pending_data = pending if isinstance(pending, Mapping) else {}

        def pick(name: str, row_key: str | None = None) -> str | None:
            for source, key in ((pending_data, name), (override, name), (row, row_key or name)):
                value = source.get(key) if isinstance(source, Mapping) else None
                if isinstance(value, str) and value:
                    return value
            return None

        workspace = pick("workspace", "cwd") or ""
        if not workspace or not Path(workspace).is_dir():
            raise CodexBridgeError("WORKSPACE_NOT_FOUND", f"Workspace directory not found: {workspace}")
        model = pick("model") or ""
        if not model:
            raise _DaemonDispatchUnavailable("session has no model for daemon dispatch")
        provider = pick("provider") or "openai"
        effort = pick("reasoning_effort") or "medium"
        sandbox_mode = pick("sandbox_mode") or DEFAULT_SANDBOX_MODE
        if sandbox_mode not in SANDBOX_MODES:
            sandbox_mode = DEFAULT_SANDBOX_MODE
        turn_id = str(uuid.uuid4())
        reservation = self._session_reservation(session_id)
        if not reservation.acquire():
            raise CodexBridgeError("SESSION_BUSY", f"Session '{session_id}' is busy.")
        try:
            # Reconcile any previous daemon-owned turn and enforce busy before dispatching.
            fresh = self._read_state()
            existing = fresh["last_turn"].get(session_id)
            if isinstance(existing, Mapping) and existing.get("status") in ("starting", "running", "deleting"):
                if existing.get("via_daemon") is True and existing.get("status") in ("starting", "running"):
                    self._sync_daemon_turn(session_id, existing)
                    fresh = self._read_state()
                    existing = fresh["last_turn"].get(session_id)
                if isinstance(existing, Mapping) and existing.get("status") in ("starting", "running", "deleting"):
                    raise CodexBridgeError("SESSION_BUSY", f"Session '{session_id}' is busy.")
            try:
                status = self.ensure_daemon()
                discovery = self._read_daemon_discovery()
                if discovery is None or not status.get("running"):
                    raise _DaemonDispatchUnavailable("daemon discovery unavailable after ensure")
                request_timeout = max(2.0, min(wait_limit if wait else DAEMON_DEFAULT_TIMEOUT_SEC, 30.0))
                turn_timeout = max(1.0, min(float(timeout_sec) if isinstance(timeout_sec, (int, float)) and not isinstance(timeout_sec, bool) else 1800.0, 1800.0))
                code, body = self._daemon_request(
                    discovery["port"], "POST", "/turns", token=discovery["token"], timeout=request_timeout,
                    body={
                        "turn_id": turn_id, "session_id": session_id, "workspace": workspace, "model": model,
                        "provider": provider, "reasoning_effort": effort, "sandbox_mode": sandbox_mode,
                        "prompt": prompt, "timeout_sec": turn_timeout,
                    },
                )
            except (CodexBridgeError, OSError, http.client.HTTPException, ValueError) as error:
                raise _DaemonDispatchUnavailable(type(error).__name__) from error
            if code != 202 or not isinstance(body, Mapping) or body.get("ok") is not True:
                raise _DaemonDispatchUnavailable(f"daemon rejected turn with HTTP {code}")
            daemon_pid = status.get("pid") if isinstance(status.get("pid"), int) and not isinstance(status.get("pid"), bool) else None
            # The daemon accepted the turn: publish it in last_turn under the state lock so
            # wait_session/send_task observe the real in-flight turn instead of reporting idle.
            with self._state_transaction() as current:
                current["last_turn"][session_id] = {
                    "turn_id": turn_id, "status": "running", "started_at": _now_ms(), "finished_at": None,
                    "last_assistant_message": "", "error": None, "returncode": None,
                    "model": model, "provider": provider, "reasoning_effort": effort, "sandbox_mode": sandbox_mode,
                    "workspace": workspace, "via_daemon": True, "daemon_pid": daemon_pid,
                    "worker_pid": None, "worker_started_at": None, "worker_create_time": None,
                }
                pending = current["pending_sessions"].get(session_id)
                if isinstance(pending, dict):
                    pending["updated_at"] = _now_ms()
        finally:
            reservation.release()
        if not wait:
            return {"ok": True, "session_id": session_id, "turn_id": turn_id, "status": "running"}
        result = self.wait_session(session_id, wait_limit)
        result["turn_id"] = turn_id
        return result

    def _daemon_turn_poll(self, turn_id: str, timeout: float = DAEMON_HEALTH_TIMEOUT_SEC) -> tuple[str, Mapping[str, Any] | None]:
        """GET /turns/{turn_id}; ('ok', body) on a valid 200 reply, ('offline', None) otherwise."""
        discovery = self._read_daemon_discovery()
        if discovery is None:
            return "offline", None
        try:
            code, body = self._daemon_request(
                discovery["port"], "GET", f"/turns/{turn_id}", token=discovery["token"],
                timeout=max(0.1, float(timeout)),
            )
        except (OSError, http.client.HTTPException, ValueError):
            return "offline", None
        if code != 200 or not isinstance(body, Mapping) or body.get("ok") is not True:
            return "offline", None
        return "ok", body

    def _write_daemon_turn_result(self, session_id: str, turn_id: Any, status: str, message: str = "", error: str | None = None) -> bool:
        """Atomically write a daemon terminal state back to last_turn if it still owns the slot."""
        try:
            with self._state_transaction() as current:
                turn = current["last_turn"].get(session_id)
                if not isinstance(turn, dict) or turn.get("turn_id") != turn_id or turn.get("via_daemon") is not True:
                    return False
                turn["status"] = status
                turn["finished_at"] = _now_ms()
                turn["last_assistant_message"] = message
                turn["error"] = error
                return True
        except (OSError, CodexBridgeError, ValueError) as exc:
            sys.stderr.write(f"codex-bridge daemon turn writeback failed: {type(exc).__name__}\n")
            return False

    def _sync_daemon_turn(self, session_id: str, turn: Mapping[str, Any], timeout: float = DAEMON_HEALTH_TIMEOUT_SEC) -> bool:
        """Poll the daemon for a via_daemon turn and settle last_turn on terminal/offline.

        Returns True only when last_turn was updated (caller should re-read state).
        """
        turn_id = turn.get("turn_id")
        if not isinstance(turn_id, str) or not _is_valid_turn_id(turn_id):
            return self._write_daemon_turn_result(session_id, turn_id, "failed", "", "DAEMON_OFFLINE")
        kind, body = self._daemon_turn_poll(turn_id, timeout)
        if kind != "ok" or body is None:
            return self._write_daemon_turn_result(session_id, turn_id, "failed", "", "DAEMON_OFFLINE")
        status = body.get("status")
        if status == "completed":
            message = body.get("last_assistant_message") if isinstance(body.get("last_assistant_message"), str) else ""
            return self._write_daemon_turn_result(session_id, turn_id, "idle", message, None)
        if status == "failed":
            error = body.get("error") if isinstance(body.get("error"), str) and body.get("error") else "DAEMON_TURN_FAILED"
            return self._write_daemon_turn_result(session_id, turn_id, "failed", "", error)
        if status == "cancelled":
            error = body.get("error") if isinstance(body.get("error"), str) and body.get("error") else "CANCELLED"
            return self._write_daemon_turn_result(session_id, turn_id, "failed", "", error)
        return False

    def _promote_pending(self, old_session_id: str, new_session_id: str, turn_id: str) -> str:
        with self._state_transaction() as state:
            meta = state["pending_sessions"].pop(old_session_id, None)
            if isinstance(meta, dict):
                meta["session_id"] = new_session_id
                state["pending_sessions"][new_session_id] = meta
                if state.get("default_session_id") == old_session_id:
                    state["default_session_id"] = new_session_id
                    if not state.get("default_workspace") and isinstance(meta.get("workspace"), str):
                        state["default_workspace"] = meta["workspace"]
            managed = state["managed_session_ids"]
            had_old = old_session_id in managed or isinstance(meta, dict)
            state["managed_session_ids"] = [value for value in managed if value != old_session_id]
            if had_old and new_session_id not in state["managed_session_ids"]:
                state["managed_session_ids"].append(new_session_id)
            archived_record = state["archived_sessions"].pop(old_session_id, None)
            if isinstance(archived_record, Mapping) and archived_record.get("archived") is True:
                state["archived_sessions"][new_session_id] = dict(archived_record)
            old_turn = state["last_turn"].pop(old_session_id, None)
            if isinstance(old_turn, Mapping) and old_turn.get("turn_id") == turn_id:
                promoted = dict(old_turn)
                # Remember the placeholder session id so legacy no-PID
                # recovery also checks the original session lock.
                if not isinstance(promoted.get("origin_session_id"), str) or not promoted.get("origin_session_id"):
                    promoted["origin_session_id"] = old_session_id
                state["last_turn"][new_session_id] = promoted
            old_override = state["session_models"].pop(old_session_id, None)
            if isinstance(old_override, Mapping):
                state["session_models"][new_session_id] = dict(old_override)
            state["deleted_sessions"].pop(new_session_id, None)
            state["aliases"][old_session_id] = new_session_id
            for alias, target in list(state["aliases"].items()):
                if target == old_session_id and alias != old_session_id:
                    state["aliases"][alias] = new_session_id
        return new_session_id

    def _finish_turn(
        self,
        session_id: str,
        turn_id: str,
        status: str,
        failure: str | None,
        message: str,
        returncode: int | None,
        *,
        only_active: bool = False,
    ) -> None:
        finished = _now_ms()
        with self._state_transaction() as state:
            turn = state["last_turn"].get(session_id)
            if isinstance(turn, dict) and turn.get("turn_id") == turn_id:
                if only_active and turn.get("status") not in ("starting", "running"):
                    return
                turn["status"] = status
                turn["finished_at"] = finished
                turn["last_assistant_message"] = message
                turn["error"] = failure
                turn["returncode"] = returncode
            pending = state["pending_sessions"].get(session_id)
            if isinstance(pending, dict):
                pending["updated_at"] = max(_as_int(pending.get("updated_at")) or 0, finished)

    def _settle_failed_turn(self, session_id: str, turn_id: str, detail: str) -> bool:
        """Settle a turn failed only if it still matches ``turn_id``."""
        try:
            with self._state_transaction() as state:
                turn = state["last_turn"].get(session_id)
                if isinstance(turn, dict) and turn.get("turn_id") == turn_id and turn.get("status") in ("starting", "running"):
                    turn["status"] = "failed"
                    turn["finished_at"] = _now_ms()
                    turn["error"] = detail
                    turn["returncode"] = None
                    return True
        except CodexBridgeError:
            # State lock contention during failure handling: the next liveness
            # probe will see the missing/dead worker and reclaim the turn.
            return False
        return False

    @staticmethod
    def _stop_process(process: Any) -> None:
        if process is None:
            return
        with contextlib.suppress(OSError):
            if process.poll() is None:
                process.kill()
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=5)

    def _execute_codex_attempt(
        self,
        session_id: str,
        turn_id: str,
        prompt: str,
        args: list[str],
        output_path: Path,
        is_new: bool,
        cwd: str | None,
    ) -> dict[str, Any]:
        """Execute one codex child to completion without settling the turn."""
        process: subprocess.Popen[str] | None = None
        failure: str | None = None
        last_item_message = ""
        new_thread_id: str | None = None
        returncode: int | None = None
        try:
            # Re-check the .out path right before launching codex; the worker
            # must never let codex write through a link / reparse point.
            if _is_link_or_reparse(output_path) or _is_link_or_reparse(output_path.parent):
                raise CodexBridgeError("INVALID_REQUEST", "Turn output path must not be a link or reparse point.")
            popen_options: dict[str, Any] = {}
            if os.name == "nt":
                # The worker has no console; keep codex.exe silent as well so
                # no visible console window flashes for it or its children.
                popen_options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            process = subprocess.Popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=self._subprocess_env(),
                cwd=cwd,
                **popen_options,
            )
            # Record codex child identity under the state lock so liveness
            # checks keep the turn alive while codex still runs.
            try:
                recorded = self._record_codex_pid(session_id, turn_id, process)
            except Exception:
                recorded = False
            if not recorded:
                # Never continue with an unregistered codex child: stop it and
                # let the caller settle the turn as failed.
                self._stop_process(process)
                return {"session_id": session_id, "failure": "CODEX_PID_RECORD_FAILED", "message": "",
                        "returncode": None, "stderr": "", "pid_record_failed": True}

            def write_prompt() -> None:
                try:
                    if process is not None and process.stdin is not None:
                        process.stdin.write(prompt)
                        process.stdin.close()
                except (BrokenPipeError, OSError, ValueError):
                    pass

            stderr_chunks: list[str] = []

            def read_stderr() -> None:
                try:
                    if process is not None and process.stderr is not None:
                        stderr_chunks.append(process.stderr.read() or "")
                except (OSError, ValueError):
                    pass

            stdin_thread = threading.Thread(target=write_prompt, daemon=True)
            stderr_thread = threading.Thread(target=read_stderr, daemon=True)
            stdin_thread.start()
            stderr_thread.start()
            assert process.stdout is not None
            for raw_line in process.stdout:
                line = raw_line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, Mapping):
                    continue
                event_type = event.get("type")
                if event_type == "thread.started":
                    reported = _thread_id_from_event(event)
                    if reported and new_thread_id is None:
                        if is_new and reported.startswith(PENDING_PREFIX):
                            failure = failure or "Codex reported an invalid placeholder thread_id."
                        else:
                            new_thread_id = reported
                            if is_new and reported != session_id:
                                try:
                                    session_id = self._promote_pending(session_id, reported, turn_id)
                                except CodexBridgeError as error:
                                    failure = failure or f"Unable to promote pending session: {error.message}"
                elif event_type == "item.completed":
                    item = event.get("item")
                    if isinstance(item, Mapping) and item.get("type") == "agent_message":
                        message = _assistant_text(item)
                        if message:
                            last_item_message = message
                elif event_type in ("error", "turn.failed", "stream_error"):
                    failure = failure or _event_error(event)
            returncode = process.wait()
            stdin_thread.join(timeout=1.0)
            stderr_thread.join(timeout=1.0)
            stderr_text = "".join(stderr_chunks)
            if failure is None and returncode != 0:
                detail = _trim(stderr_text) or f"codex exec exited with code {returncode}"
                failure = detail
            if is_new and not new_thread_id:
                failure = failure or "Codex did not report a thread_id in the thread.started event."
            final_message = last_item_message
            try:
                if output_path.is_file():
                    written = output_path.read_text(encoding="utf-8", errors="replace").strip()
                    if written:
                        final_message = written
            except OSError:
                pass
            return {"session_id": session_id, "failure": failure, "message": final_message,
                    "returncode": returncode, "stderr": stderr_text, "pid_record_failed": False}
        except Exception as error:  # noqa: BLE001 - background worker must always settle state
            if process is not None and process.poll() is None:
                with contextlib.suppress(OSError):
                    process.kill()
                with contextlib.suppress(OSError):
                    process.wait(timeout=5)
            detail = _trim(f"Codex execution failed: {error}")
            return {"session_id": session_id, "failure": detail, "message": last_item_message,
                    "returncode": None, "stderr": "", "pid_record_failed": False}
        finally:
            if process is not None:
                for stream in (process.stdin, process.stdout, process.stderr):
                    if stream is not None:
                        with contextlib.suppress(OSError, ValueError):
                            stream.close()

    def _provider_fallback_plan(
        self,
        session_id: str,
        turn_id: str,
        failure: str | None,
        stderr_text: str,
    ) -> dict[str, str] | None:
        """Return the single allowed quota fallback, or None when ineligible."""
        if not (_is_quota_exhausted_error(failure) or _is_quota_exhausted_error(stderr_text)):
            return None
        try:
            state = self._read_state()
        except CodexBridgeError as error:
            _log_fallback_skip(f"state unreadable: {error.code}")
            return None
        turn = state["last_turn"].get(session_id)
        if not isinstance(turn, Mapping) or turn.get("turn_id") != turn_id:
            return None
        if turn.get("provider_fallback") is not None or turn.get("fallback_attempted") is True:
            return None
        policy = state["provider_policy"]
        primary = policy["primary_provider"]
        fallback = policy["fallback_provider"]
        if not isinstance(fallback, str) or not fallback or fallback == primary:
            return None
        model = turn.get("model")
        if not isinstance(model, str) or not model.strip():
            return None
        try:
            models = self.list_models()
        except CodexBridgeError as error:
            _log_fallback_skip(f"catalog unreadable: {error.code}")
            return None
        current = turn.get("provider")
        if not isinstance(current, str) or not current.strip():
            candidates = {item.get("provider") for item in models if item.get("id") == model} - {None}
            current = next(iter(candidates)) if len(candidates) == 1 else primary
        current = current.strip()
        # Only the configured primary (or an unspecified provider) falls back.
        if current != primary or fallback == current:
            return None
        if not any(item.get("id") == model and item.get("provider") == fallback for item in models):
            return None
        return {"from_provider": current, "to_provider": fallback, "reason": "quota_exhausted"}

    def _build_fallback_command(self, session_id: str, turn_id: str, provider: str) -> list[str] | None:
        try:
            state = self._read_state()
            turn = state["last_turn"].get(session_id)
            if not isinstance(turn, Mapping) or turn.get("turn_id") != turn_id:
                return None
            model = turn.get("model") if isinstance(turn.get("model"), str) and turn.get("model") else None
            effort = turn.get("reasoning_effort") if isinstance(turn.get("reasoning_effort"), str) else None
            sandbox = turn.get("sandbox_mode") if turn.get("sandbox_mode") in SANDBOX_MODES else None
            return self._build_command(
                self._require_codex_bin(), session_id, session_id.startswith(PENDING_PREFIX),
                _safe_text(turn.get("workspace")), sandbox, model, effort, self._output_path(turn_id), provider=provider,
            )
        except CodexBridgeError as error:
            _log_fallback_skip(f"retry command unavailable: {error.code}")
            return None

    def _begin_fallback_attempt(self, session_id: str, turn_id: str, plan: Mapping[str, str]) -> bool:
        with self._state_transaction() as state:
            turn = state["last_turn"].get(session_id)
            if not isinstance(turn, dict) or turn.get("turn_id") != turn_id:
                return False
            turn.update(status="running", finished_at=None, error=None, returncode=None)
            turn["provider"] = plan["to_provider"]
            turn["provider_fallback"] = dict(plan)
            turn["fallback_attempted"] = True
        return True

    def _run_turn(
        self,
        session_id: str,
        turn_id: str,
        prompt: str,
        args: list[str],
        output_path: Path,
        is_new: bool,
        reservation: _SessionReservation | None,
        workspace: str = "",
        job_path: Path | None = None,
    ) -> None:
        cwd = workspace if workspace and Path(workspace).is_dir() else None
        try:
            result = self._execute_codex_attempt(session_id, turn_id, prompt, args, output_path, is_new, cwd)
            session_id = result["session_id"]
            failure = result["failure"]
            if failure is not None and not result["pid_record_failed"]:
                plan = self._provider_fallback_plan(session_id, turn_id, failure, result["stderr"])
                if plan is not None:
                    retry_args = self._build_fallback_command(session_id, turn_id, plan["to_provider"])
                    if retry_args is not None and self._begin_fallback_attempt(session_id, turn_id, plan):
                        # Exactly one fallback attempt, never re-evaluated for another switch.
                        result = self._execute_codex_attempt(
                            session_id, turn_id, prompt, retry_args, output_path,
                            session_id.startswith(PENDING_PREFIX), cwd,
                        )
                        session_id = result["session_id"]
                        failure = result["failure"]
            try:
                if result["pid_record_failed"]:
                    self._finish_turn(session_id, turn_id, "failed", "CODEX_PID_RECORD_FAILED", "", None, only_active=True)
                else:
                    self._finish_turn(
                        session_id, turn_id, "idle" if failure is None else "failed",
                        failure, result["message"], result["returncode"],
                    )
            except Exception as error:  # noqa: BLE001 - background worker must always settle state
                detail = "CODEX_PID_RECORD_FAILED" if result["pid_record_failed"] else _trim(f"Codex execution failed: {error}")
                self._finish_turn(session_id, turn_id, "failed", detail, result["message"], None)
            self._clear_codex_pid(session_id, turn_id)
        finally:
            if reservation is not None:
                reservation.release()
            with contextlib.suppress(OSError):
                output_path.unlink()
            with contextlib.suppress(OSError):
                output_path.parent.rmdir()
            if job_path is not None:
                self._remove_job_file(turn_id)

    def _clear_codex_pid(self, session_id: str, turn_id: str) -> bool:
        """Best-effort removal of codex child identity once the child exited."""
        try:
            with self._state_transaction() as state:
                turn = state["last_turn"].get(session_id)
                if isinstance(turn, dict) and turn.get("turn_id") == turn_id:
                    turn.pop("codex_pid", None)
                    turn.pop("codex_create_time", None)
        except CodexBridgeError:
            # Settled turn is already persisted; stale codex_pid is ignored
            # because finished turns are never probed for reclamation.
            return False
        return True

    def _record_codex_pid(self, session_id: str, turn_id: str, process: Any) -> bool:
        """Persist the codex child pid/create time for the matching live turn."""
        codex_pid = _as_int(getattr(process, "pid", None))
        if codex_pid is None or codex_pid <= 0:
            return False
        try:
            with self._state_transaction() as state:
                turn = state["last_turn"].get(session_id)
                if isinstance(turn, dict) and turn.get("turn_id") == turn_id:
                    turn["codex_pid"] = codex_pid
                    turn["codex_create_time"] = _process_create_time(codex_pid)
        except CodexBridgeError:
            # State lock contention is transient; codex keeps running and the
            # worker pid remains the primary liveness anchor.
            return False
        return True

    def _run_turn_file(self, job_path: Path) -> int:
        """Detached worker entry point: validate, claim and execute one job.

        Every failure path attempts to settle the bound turn as ``failed`` and
        to remove its own job file when the turn identity can be located.
        """
        job_name = job_path.name
        file_turn_id = job_name[: -len(".job.json")] if job_name.endswith(".job.json") else ""
        if not _is_valid_turn_id(file_turn_id):
            return 1
        try:
            expected_job = self._job_path(file_turn_id)
            if Path(os.path.abspath(job_path)) != Path(os.path.abspath(expected_job)):
                return 1
            job = self._read_job(file_turn_id)
        except Exception as error:  # noqa: BLE001 - worker entry must settle on all errors
            detail = _trim(f"Worker job validation failed: {error}", 500)
            self._settle_failed_turn_by_turn_id(file_turn_id, detail)
            self._remove_job_file(file_turn_id)
            return 1
        session_id = job["session_id"]
        turn_id = job["turn_id"]
        prompt = job["prompt"]
        # Bind job.session_id to the committed turn before claiming anything.
        try:
            committed = self._read_state()["last_turn"]
        except CodexBridgeError:
            committed = {}
        owning_ids = [
            key for key, value in committed.items()
            if isinstance(value, Mapping) and value.get("turn_id") == turn_id
        ]
        committed_turn = committed.get(session_id)
        owns_turn = isinstance(committed_turn, Mapping) and committed_turn.get("turn_id") == turn_id
        if owning_ids and not owns_turn:
            # The job names a session that does not own this turn.
            self._settle_job_session_mismatch(turn_id, session_id, "JOB_SESSION_MISMATCH")
            self._remove_job_file(turn_id)
            return 1
        reservation = self._session_reservation(session_id)
        # Local proof: only a successful claim in THIS call may settle/cleanup.
        claimed_by_self = False
        try:
            acquired = reservation.acquire()
            if not acquired:
                deadline = time.monotonic() + WORKER_LOCK_TIMEOUT_SEC
                while not acquired and time.monotonic() < deadline:
                    time.sleep(0.02)
                    acquired = reservation.acquire()
            if not acquired:
                # Only a claim made by this very call may fail the turn and
                # delete its job; never infer ownership from worker_pid alone.
                if claimed_by_self:
                    self._finish_turn(session_id, turn_id, "failed", "Unable to acquire session reservation for worker.", "", None, only_active=True)
                    self._remove_job_file(turn_id)
                    return 1
                return 0
            try:
                claim = self._claim_worker_turn(session_id, turn_id)
                if claim == "duplicate":
                    # A live worker already owns this turn: exit quietly and
                    # never touch its state or job file.
                    return 0
                if claim != "claimed":
                    return 1
                claimed_by_self = True
                state = self._read_state()
                turn = state["last_turn"].get(session_id)
                if not isinstance(turn, Mapping) or turn.get("turn_id") != turn_id:
                    if turn is None or turn.get("turn_id") != turn_id:
                        self._settle_job_session_mismatch(turn_id, session_id, "JOB_SESSION_MISMATCH")
                    return 1
                # Check the job's session binding against the (possibly newly
                # committed) record after the claim.
                committed_origin = turn.get("origin_session_id")
                if turn.get("worker_pid") != os.getpid() or (
                    isinstance(committed_origin, str) and committed_origin != session_id
                ):
                    self._settle_job_session_mismatch(turn_id, session_id, "JOB_SESSION_MISMATCH")
                    return 1
                args, workspace, is_new = self._build_worker_command(session_id, turn_id, turn)
                self._run_turn(
                    session_id,
                    turn_id,
                    prompt,
                    args,
                    self._output_path(turn_id),
                    is_new,
                    reservation,
                    workspace,
                    job_path=job_path,
                )
            finally:
                reservation.release()
        except Exception as error:  # noqa: BLE001 - worker entry must always settle state
            detail = _trim(f"Codex worker failed: {error}", 500)
            if claimed_by_self and self._worker_holds_claim(session_id, turn_id):
                self._finish_turn(session_id, turn_id, "failed", detail, "", None, only_active=True)
            if claimed_by_self:
                self._remove_job_file(turn_id)
            return 1
        finally:
            # Only the worker that actually claimed this turn may delete its
            # job; a duplicate/mismatched worker must leave it untouched.
            if claimed_by_self:
                self._remove_job_file(turn_id)
        return 0

    def _settle_failed_turn_by_turn_id(self, turn_id: str, detail: str) -> bool:
        """Settle a failed turn located only by turn_id (e.g. corrupt job).

        Only unclaimed ``starting`` turns (worker_pid None/0/own PID) or a
        ``running`` turn already owned by this process may be failed here: a
        duplicate worker must never fail a turn that another live PID claimed.
        """
        if not _is_valid_turn_id(turn_id):
            return False
        own_pid = os.getpid()
        try:
            with self._state_transaction() as state:
                for turn in state["last_turn"].values():
                    if not isinstance(turn, dict) or turn.get("turn_id") != turn_id:
                        continue
                    status = turn.get("status")
                    pid = turn.get("worker_pid")
                    if turn.get("worker_claimed") is True and not (status == "running" and pid == own_pid):
                        continue
                    if status == "starting" and pid in (None, 0, own_pid):
                        pass
                    elif status == "running" and pid == own_pid:
                        pass
                    else:
                        continue
                    turn["status"] = "failed"
                    turn["finished_at"] = _now_ms()
                    turn["error"] = detail
                    turn["returncode"] = None
                    turn.pop("codex_pid", None)
                    turn.pop("codex_create_time", None)
                    return True
        except CodexBridgeError:
            # State lock contention: leave settlement to the next liveness probe.
            return False
        return False

    def wait_session(self, session_id: str | None = None, timeout_sec: float = DEFAULT_TOOL_WAIT_TIMEOUT_SEC) -> dict[str, Any]:
        limit = self._wait_limit(timeout_sec)
        started = self._clock()
        deadline = started + limit
        state = self._read_state()
        if session_id is None:
            bound = state.get("default_session_id")
            if not isinstance(bound, str) or not bound:
                raise CodexBridgeError("NO_BOUND_SESSION", "No default session is bound.")
            session_id = bound
        elif not isinstance(session_id, str) or not session_id.strip():
            raise CodexBridgeError("INVALID_REQUEST", "session_id must be a non-empty string.")
        current_id = _resolve_alias(state, session_id.strip())
        while True:
            state = self._read_state()
            current_id = _resolve_alias(state, current_id)
            if current_id in state["deleted_sessions"]:
                raise CodexBridgeError("SESSION_NOT_FOUND", f"Session '{current_id}' was not found.")
            turn = state["last_turn"].get(current_id)
            exists = current_id in state["pending_sessions"] or isinstance(turn, Mapping)
            if not exists and self._find_db_row(current_id) is None:
                raise CodexBridgeError("SESSION_NOT_FOUND", f"Session '{current_id}' was not found.")
            status = "running"
            completed = False
            timed_out = False
            failed = False
            error: str | None = None
            message = ""
            if not isinstance(turn, Mapping):
                status, completed, timed_out = "idle", True, False
            else:
                turn_status = turn.get("status")
                message = _safe_text(turn.get("last_assistant_message"))
                if turn_status in ("starting", "running") and turn.get("via_daemon") is True:
                    # Canonical daemon-owned turn: reconcile via GET /turns/{turn_id} on every poll.
                    remaining = max(0.0, deadline - self._clock())
                    if self._sync_daemon_turn(current_id, turn, timeout=max(0.1, min(DAEMON_HEALTH_TIMEOUT_SEC, remaining))):
                        continue
                    message = _safe_text(turn.get("last_assistant_message"))
                    if self._clock() >= deadline:
                        timed_out = True
                    else:
                        self._sleep(max(0.0, min(0.05, deadline - self._clock())))
                        continue
                if turn_status in ("starting", "running"):
                    # Reclaim dead turns within the caller's remaining budget;
                    # zero means one non-blocking attempt for both locks.
                    remaining = max(0.0, deadline - self._clock())
                    if self._reclaim_dead_turn(current_id, deadline=deadline, lock_timeout=remaining):
                        continue
                if turn_status in ("starting", "running", "deleting"):
                    if self._clock() >= deadline:
                        timed_out = True
                    else:
                        self._sleep(max(0.0, min(0.05, deadline - self._clock())))
                        continue
                elif turn_status == "failed":
                    status, failed = "idle", True
                    error_value = turn.get("error")
                    error = error_value if isinstance(error_value, str) and error_value else "Codex turn failed."
                else:
                    status, completed = "idle", True
            elapsed = round(max(0.0, self._clock() - started), 3)
            result: dict[str, Any] = {
                "ok": True,
                "session_id": current_id,
                "status": status,
                "completed": completed,
                "timed_out": timed_out,
                "elapsed_sec": elapsed,
                "last_assistant_message": message,
            }
            if failed:
                result["failed"] = True
                result["error"] = error
            if isinstance(turn, Mapping):
                provider = turn.get("provider")
                if isinstance(provider, str) and provider.strip():
                    result["model_provider"] = provider
                fallback = turn.get("provider_fallback")
                if isinstance(fallback, Mapping) and fallback.get("to_provider"):
                    result["provider_fallback"] = {
                        "from_provider": fallback.get("from_provider"),
                        "to_provider": fallback.get("to_provider"),
                        "reason": fallback.get("reason", "quota_exhausted"),
                    }
            return result

    # ----- listing ----------------------------------------------------------

    @staticmethod
    def _is_running(state: Mapping[str, Any], session_id: str) -> bool:
        turn = state["last_turn"].get(session_id)
        return isinstance(turn, Mapping) and turn.get("status") in ("starting", "running", "deleting")

    def _session_rows(self, state: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Build session rows from one state snapshot without lock-taking reclaim."""
        deleted = state["deleted_sessions"]
        rows = {row["id"]: row for row in self._read_thread_rows() if row["id"] not in deleted}
        pending = state["pending_sessions"]
        identifiers = list(rows)
        for session_id in pending:
            if session_id not in rows and session_id not in deleted:
                identifiers.append(session_id)
        sessions: list[dict[str, Any]] = []
        for session_id in identifiers:
            row = rows.get(session_id)
            meta = pending.get(session_id)
            meta = meta if isinstance(meta, Mapping) else {}
            override = state["session_models"].get(session_id)
            override = override if isinstance(override, Mapping) else {}
            if row is None and not meta:
                continue
            def pick(name: str, row_key: str | None = None) -> str | None:
                value = meta.get(name)
                if isinstance(value, str) and value:
                    return value
                if name in override:
                    value = override.get(name)
                    if isinstance(value, str) and value:
                        return value
                if row is not None:
                    value = row.get(row_key or name)
                    if isinstance(value, str) and value:
                        return value
                return None
            workspace_value = pick("workspace", "cwd") or ""
            title = pick("title") or ""
            if not title and row is not None:
                title = _safe_text(row.get("name"))
            preview = ""
            if row is not None:
                preview = _preview(row.get("first_user_message"), row.get("preview"))
            updated = 0
            if row is not None:
                updated = _as_int(row.get("updated_at_ms"))
                if updated is None:
                    updated = _as_int(row.get("updated_at"))
                updated = updated or 0
            if meta:
                updated = max(updated, _as_int(meta.get("updated_at")) or 0, _as_int(meta.get("created_at")) or 0)
            turn = state["last_turn"].get(session_id)
            if isinstance(turn, Mapping):
                updated = max(updated, _as_int(turn.get("finished_at")) or 0, _as_int(turn.get("started_at")) or 0)
            sessions.append(
                {
                    "id": session_id,
                    "title": title,
                    "workspace": workspace_value,
                    "status": "running" if self._is_running(state, session_id) else "idle",
                    "updated_at": updated,
                    "model": pick("model"),
                    "model_provider": pick("provider", "model_provider"),
                    "reasoning_effort": pick("reasoning_effort"),
                    "sandbox_mode": pick("sandbox_mode", "sandbox_policy"),
                    "current_task_preview": preview,
                    "token_usage": None,
                    "archived": self._is_archived(state, session_id),
                }
            )
        return sessions

    def _reclaim_dead_sessions(self, state: Mapping[str, Any]) -> dict[str, Any]:
        running_ids = [
            session_id
            for session_id, turn in state["last_turn"].items()
            if isinstance(turn, Mapping) and turn.get("status") in ("starting", "running")
        ]
        if running_ids:
            reclaimed = False
            for session_id in running_ids:
                reclaimed = self._reclaim_dead_turn(session_id) or reclaimed
            if reclaimed:
                return self._read_state()
        return dict(state) if not isinstance(state, dict) else state

    def list_sessions(
        self, workspace: str | None = None, include_archived: bool = False
    ) -> list[dict[str, Any]]:
        if workspace is not None and (not isinstance(workspace, str) or not workspace.strip()):
            raise CodexBridgeError("INVALID_REQUEST", "workspace must be a non-empty string.")
        if not isinstance(include_archived, bool):
            raise CodexBridgeError("INVALID_REQUEST", "include_archived must be a boolean.")
        state = self._reclaim_dead_sessions(self._read_state())
        sessions = self._session_rows(state)
        if not include_archived:
            sessions = [item for item in sessions if not item["archived"]]
        else:
            sessions = [dict(item) for item in sessions]
        if not include_archived:
            for item in sessions:
                item.pop("archived", None)
        if workspace is not None:
            key = workspace_key(workspace)
            sessions = [item for item in sessions if item["workspace"].strip() and workspace_key(item["workspace"]) == key]
        sessions.sort(key=lambda item: (-int(item["updated_at"]), item["id"]))
        return sessions

    def list_workspaces(self) -> list[dict[str, Any]]:
        groups: dict[str, dict[str, Any]] = {}
        for session in self.list_sessions():
            normalized = normalize_workspace_path(session["workspace"])
            if not normalized:
                continue
            key = workspace_key(normalized)
            group = groups.get(key)
            if group is None:
                group = {
                    "path": normalized,
                    "name": workspace_name(normalized),
                    "session_count": 0,
                    "running_count": 0,
                    "last_updated_at": 0,
                }
                groups[key] = group
            group["session_count"] += 1
            if session["status"] == "running":
                group["running_count"] += 1
            group["last_updated_at"] = max(group["last_updated_at"], int(session["updated_at"]))
        return sorted(
            groups.values(),
            key=lambda item: (-int(item["last_updated_at"]), item["path"].lower()),
        )

    # ----- soft archive and cleanup -----------------------------------------

    @staticmethod
    def _validate_cleanup_args(workspace: Any, keep_per_workspace: Any, dry_run: Any, hard_delete: Any, min_age_sec: Any) -> None:
        if workspace is not None and (not isinstance(workspace, str) or not workspace.strip()):
            raise CodexBridgeError("INVALID_REQUEST", "workspace must be a non-empty string.")
        if isinstance(keep_per_workspace, bool) or not isinstance(keep_per_workspace, int) or not 0 <= keep_per_workspace <= 1000:
            raise CodexBridgeError("INVALID_REQUEST", "keep_per_workspace must be an integer between 0 and 1000.")
        if not isinstance(dry_run, bool):
            raise CodexBridgeError("INVALID_REQUEST", "dry_run must be a boolean.")
        if not isinstance(hard_delete, bool):
            raise CodexBridgeError("INVALID_REQUEST", "hard_delete must be a boolean.")
        if isinstance(min_age_sec, bool) or not isinstance(min_age_sec, (int, float)) or not math.isfinite(min_age_sec) or min_age_sec < 0:
            raise CodexBridgeError("INVALID_REQUEST", "min_age_sec must be a non-negative number.")

    def _plan_cleanup(self, state: Mapping[str, Any], managed: list[str], keep_per_workspace: int, min_age_sec: float, now_ms: int, workspace: str | None) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        """Pure candidate selection over one normalized state snapshot."""
        managed_set = set(managed)
        workspace_filter = workspace_key(workspace) if workspace is not None else None
        groups: dict[str, list[dict[str, Any]]] = {}
        skipped: list[dict[str, str]] = []
        for item in self._session_rows(state):
            session_id = item["id"]
            if session_id not in managed_set or item["archived"]:
                continue
            if workspace_filter is not None and (not item["workspace"].strip() or workspace_key(item["workspace"]) != workspace_filter):
                continue
            normalized = normalize_workspace_path(item["workspace"])
            if not normalized:
                skipped.append({"session_id": session_id, "reason": "missing_workspace"})
                continue
            groups.setdefault(workspace_key(normalized), []).append(item)
        bound_raw = state.get("default_session_id")
        bound = _resolve_alias(state, bound_raw) if isinstance(bound_raw, str) and bound_raw else None
        min_age_ms = float(min_age_sec) * 1000.0
        candidates: list[dict[str, Any]] = []
        for key in sorted(groups):
            bucket = sorted(groups[key], key=lambda item: (-int(item["updated_at"]), item["id"]))
            for item in bucket[keep_per_workspace:]:
                session_id = item["id"]
                if item["status"] == "running" or self._is_running(state, session_id):
                    skipped.append({"session_id": session_id, "reason": "busy"})
                    continue
                if bound is not None and session_id == bound:
                    skipped.append({"session_id": session_id, "reason": "bound"})
                    continue
                if now_ms - int(item["updated_at"]) < min_age_ms:
                    skipped.append({"session_id": session_id, "reason": "protected_new_session"})
                    continue
                candidates.append({"session_id": session_id, "title": item["title"], "workspace": item["workspace"], "updated_at": item["updated_at"]})
        candidates.sort(key=lambda item: (int(item["updated_at"]), str(item["session_id"])))
        return candidates, skipped

    def cleanup_sessions(self, workspace: str | None = None, keep_per_workspace: int = 3, dry_run: bool = True, hard_delete: bool = False, min_age_sec: float = 60) -> dict[str, Any]:
        """Soft-archive (default) or hard-delete only bridge-managed stale sessions."""
        self._validate_cleanup_args(workspace, keep_per_workspace, dry_run, hard_delete, min_age_sec)
        state = self._read_state()
        if not dry_run:
            # Reclaiming dead workers writes state and removes job files, so it
            # must never run on the read-only preview path.
            state = self._reclaim_dead_sessions(state)
        candidates, skipped = self._plan_cleanup(state, self._managed_session_ids(state), keep_per_workspace, min_age_sec, _now_ms(), workspace)
        archived_ids: list[str] = []
        deleted_ids: list[str] = []
        result: dict[str, Any] = {"ok": True, "dry_run": dry_run, "keep_per_workspace": keep_per_workspace, "hard_delete": hard_delete, "candidates": candidates, "archived_ids": archived_ids, "deleted_ids": deleted_ids, "skipped": skipped}
        if dry_run or not candidates:
            return result
        for candidate in candidates:
            session_id = str(candidate["session_id"])
            reservation = self._session_reservation(session_id)
            if not reservation.acquire():
                skipped.append({"session_id": session_id, "reason": "busy"})
                continue
            try:
                try:
                    with _exclusive_lock(self._state_lock_path, f"state:{self._home_key}", STATE_LOCK_TIMEOUT_SEC):
                        fresh = self._read_state()
                        if _resolve_alias(fresh, session_id) != session_id or session_id in fresh["deleted_sessions"]:
                            skipped.append({"session_id": session_id, "reason": "changed_since_scan"})
                            continue
                        fresh_candidates, fresh_skipped = self._plan_cleanup(fresh, self._managed_session_ids(fresh), keep_per_workspace, min_age_sec, _now_ms(), workspace)
                        if session_id not in {entry["session_id"] for entry in fresh_candidates}:
                            reason = next((entry["reason"] for entry in fresh_skipped if entry["session_id"] == session_id), "retained")
                            skipped.append({"session_id": session_id, "reason": reason})
                            continue
                        stamp = _now_ms()
                        if hard_delete:
                            self._forget_managed(fresh, session_id)
                            fresh["deleted_sessions"][session_id] = stamp
                            deleted_ids.append(session_id)
                        else:
                            fresh["archived_sessions"][session_id] = {"archived": True, "archived_at": stamp}
                            pending = fresh["pending_sessions"].get(session_id)
                            if isinstance(pending, dict):
                                pending["archived"] = True
                                pending["archived_at"] = stamp
                            archived_ids.append(session_id)
                        self._write_state(fresh)
                except TimeoutError as error:
                    raise CodexBridgeError("STATE_BUSY", "Timed out waiting for the bridge state lock.") from error
            finally:
                reservation.release()
        return result

    def unarchive_session(self, session_id: str) -> dict[str, Any]:
        """Clear archived/archived_at (idempotent, no write when already visible)."""
        if not isinstance(session_id, str) or not session_id.strip():
            raise CodexBridgeError("INVALID_REQUEST", "session_id must be a non-empty string.")
        requested = session_id.strip()
        target = requested
        changed = False
        try:
            with _exclusive_lock(self._state_lock_path, f"state:{self._home_key}", STATE_LOCK_TIMEOUT_SEC):
                state = self._read_state()
                target = _resolve_alias(state, requested)
                if target in state["archived_sessions"]:
                    state["archived_sessions"].pop(target, None)
                    changed = True
                pending = state["pending_sessions"].get(target)
                if isinstance(pending, dict) and ("archived" in pending or "archived_at" in pending):
                    pending.pop("archived", None)
                    pending.pop("archived_at", None)
                    changed = True
                if changed:
                    self._write_state(state)
        except TimeoutError as error:
            raise CodexBridgeError("STATE_BUSY", "Timed out waiting for the bridge state lock.") from error
        return {"ok": True, "session_id": target, "archived": False, "unarchived": changed}

    # ----- health and delete ------------------------------------------------

    def health(self) -> dict[str, Any]:
        codex_bin = self._require_codex_bin()
        db_readable = self._db_readable()
        try:
            completed = subprocess.run(
                [codex_bin, "--version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=CODEX_VERSION_TIMEOUT_SEC,
                env=self._subprocess_env(),
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "version": None,
                "codex_home": str(self.codex_home),
                "db_readable": db_readable,
                "error": "CODEX_VERSION_TIMEOUT",
                "message": "codex --version timed out.",
            }
        except OSError as error:
            return {
                "ok": False,
                "version": None,
                "codex_home": str(self.codex_home),
                "db_readable": db_readable,
                "error": "CODEX_VERSION_FAILED",
                "message": f"Unable to run codex --version: {error}",
            }
        version_text = (completed.stdout or completed.stderr or "").strip().splitlines()
        version = version_text[0].strip() if version_text else None
        if completed.returncode != 0:
            return {
                "ok": False,
                "version": version,
                "codex_home": str(self.codex_home),
                "db_readable": db_readable,
                "error": "CODEX_VERSION_FAILED",
                "message": _trim(completed.stderr or completed.stdout or f"codex --version exited {completed.returncode}"),
            }
        return {
            "ok": True,
            "version": version,
            "codex_home": str(self.codex_home),
            "db_readable": db_readable,
        }

    def _delete_codex_session(self, codex_bin: str, session_id: str) -> None:
        try:
            completed = subprocess.run(
                [codex_bin, "delete", session_id],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=CODEX_DELETE_TIMEOUT_SEC,
                env=self._subprocess_env(),
            )
        except subprocess.TimeoutExpired as error:
            raise CodexBridgeError("INTERNAL_ERROR", "codex delete timed out.") from error
        except OSError as error:
            raise CodexBridgeError("INTERNAL_ERROR", f"Unable to run codex delete: {error}") from error
        if completed.returncode == 0:
            return
        detail = _trim((completed.stderr or "") + "\n" + (completed.stdout or ""))
        lowered = detail.lower()
        unsupported_markers = (
            "unrecognized subcommand",
            "unknown subcommand",
            "unexpected argument 'delete'",
            "unexpected argument \"delete\"",
            "no such subcommand",
        )
        if any(marker in lowered for marker in unsupported_markers):
            raise CodexBridgeError("SESSION_DELETE_UNSUPPORTED", "This Codex CLI does not support 'codex delete'.")
        raise CodexBridgeError("INTERNAL_ERROR", detail or f"codex delete exited with code {completed.returncode}")

    def delete_session(self, session_id: str) -> dict[str, Any]:
        if not isinstance(session_id, str) or not session_id.strip():
            raise CodexBridgeError("INVALID_REQUEST", "session_id must be a non-empty string.")
        state = self._read_state()
        session_id = _resolve_alias(state, session_id.strip())
        reservation = self._session_reservation(session_id)
        if not reservation.acquire():
            raise CodexBridgeError("SESSION_BUSY", f"Session '{session_id}' is busy.")
        marked = False
        deleted = False
        previous_status: str | None = None
        try:
            with self._state_transaction() as current:
                session_id = _resolve_alias(current, session_id)
                if session_id in current["deleted_sessions"]:
                    raise CodexBridgeError("SESSION_NOT_FOUND", f"Session '{session_id}' was not found.")
                pending = current["pending_sessions"].get(session_id)
                row = None if isinstance(pending, Mapping) else self._find_db_row(session_id)
                if not isinstance(pending, Mapping) and row is None:
                    raise CodexBridgeError("SESSION_NOT_FOUND", f"Session '{session_id}' was not found.")
                turn = current["last_turn"].get(session_id)
                if isinstance(turn, Mapping) and turn.get("status") in ("starting", "running"):
                    self._reclaim_if_dead(current, session_id)
                    turn = current["last_turn"].get(session_id)
                if isinstance(turn, Mapping) and turn.get("status") in ("starting", "running", "deleting"):
                    raise CodexBridgeError("SESSION_BUSY", f"Session '{session_id}' is busy.")
                bound = current.get("default_session_id")
                if isinstance(bound, str) and _resolve_alias(current, bound) == session_id:
                    raise CodexBridgeError("SESSION_BOUND", f"Session '{session_id}' is the current default binding.")
                if session_id.startswith(PENDING_PREFIX):
                    self._forget_managed(current, session_id)
                    return {"ok": True, "session_id": session_id, "deleted_session_ids": [session_id]}
                codex_bin = self._require_codex_bin()
                previous_status = turn.get("status") if isinstance(turn, Mapping) else None
                if not isinstance(turn, dict):
                    turn = {"turn_id": str(uuid.uuid4()), "last_assistant_message": "", "error": None, "returncode": None}
                    current["last_turn"][session_id] = turn
                turn["status"] = "deleting"
                marked = True
            self._delete_codex_session(codex_bin, session_id)
            with self._state_transaction() as current:
                self._forget_managed(current, session_id)
                current["deleted_sessions"][session_id] = _now_ms()
            deleted = True
            return {"ok": True, "session_id": session_id, "deleted_session_ids": [session_id]}
        finally:
            if marked and not deleted:
                with contextlib.suppress(CodexBridgeError):
                    with self._state_transaction() as current:
                        turn = current["last_turn"].get(session_id)
                        if isinstance(turn, dict) and turn.get("status") == "deleting":
                            turn["status"] = previous_status or "idle"
            reservation.release()


# Module-level convenience wrappers. A fresh bridge reads the current env and
# state file on every call; background turns keep their own instance alive.
def health() -> dict[str, Any]:
    return CodexBridge().health()


def get_daemon_status() -> dict[str, Any]:
    return CodexBridge().get_daemon_status()


def ensure_daemon(timeout_sec: float = DAEMON_DEFAULT_TIMEOUT_SEC) -> dict[str, Any]:
    return CodexBridge().ensure_daemon(timeout_sec)


def list_workspaces() -> list[dict[str, Any]]:
    return CodexBridge().list_workspaces()


def list_sessions(workspace: str | None = None, include_archived: bool = False) -> list[dict[str, Any]]:
    return CodexBridge().list_sessions(workspace, include_archived)


def cleanup_sessions(
    workspace: str | None = None,
    keep_per_workspace: int = 3,
    dry_run: bool = True,
    hard_delete: bool = False,
    min_age_sec: float = 60,
) -> dict[str, Any]:
    return CodexBridge().cleanup_sessions(workspace, keep_per_workspace, dry_run, hard_delete, min_age_sec)


def get_provider_policy() -> dict[str, Any]:
    return CodexBridge().get_provider_policy()


def set_provider_policy(
    primary_provider: str | None = None,
    fallback_provider: Any = _UNSET,
    clear_fallback: bool = False,
) -> dict[str, Any]:
    return CodexBridge().set_provider_policy(primary_provider, fallback_provider, clear_fallback)


def unarchive_session(session_id: str) -> dict[str, Any]:
    return CodexBridge().unarchive_session(session_id)


def list_models() -> list[dict[str, Any]]:
    return CodexBridge().list_models()


def get_binding() -> dict[str, Any]:
    return CodexBridge().get_binding()


def bind_session(session_id: str | None, workspace: str | None = None) -> dict[str, Any]:
    return CodexBridge().bind_session(session_id, workspace)


def create_session(
    workspace: str,
    title: str,
    model: str | None = None,
    provider: str | None = None,
    reasoning_effort: str | None = None,
    sandbox_mode: str = DEFAULT_SANDBOX_MODE,
    bind: bool = True,
) -> dict[str, Any]:
    return CodexBridge().create_session(
        workspace, title, model, provider, reasoning_effort, sandbox_mode, bind
    )


def set_session_model(
    session_id: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    return CodexBridge().set_session_model(session_id, model, provider, reasoning_effort)


def send_task(
    prompt: str,
    session_id: str | None = None,
    wait: bool = False,
    timeout_sec: float = DEFAULT_TOOL_WAIT_TIMEOUT_SEC,
) -> dict[str, Any]:
    return CodexBridge().send_task(prompt, session_id, wait, timeout_sec)


def wait_session(session_id: str | None = None, timeout_sec: float = DEFAULT_TOOL_WAIT_TIMEOUT_SEC) -> dict[str, Any]:
    return CodexBridge().wait_session(session_id, timeout_sec)


def delete_session(session_id: str) -> dict[str, Any]:
    return CodexBridge().delete_session(session_id)


def _worker_main(argv: list[str]) -> int:
    """CLI entry used by detached workers.

    Supported forms:
      codex_bridge.py --run-turn-file <home>/bridge-turns/<uuid>.job.json
      codex_bridge.py --run-turn <uuid>

    ``--run-turn-file`` always trusts ``resolve_codex_home()`` (CODEX_HOME or
    the default Codex home), never the directory of the supplied path.
    """
    turn_id = ""
    bridge: CodexBridge | None = None
    trusted_path = False
    try:
        job_path: Path | None = None
        if len(argv) == 2 and argv[0] == "--run-turn-file":
            job_path = Path(argv[1]).expanduser()
        elif len(argv) == 2 and argv[0] == "--run-turn":
            if not _is_valid_turn_id(argv[1]):
                return 2
            job_path = resolve_codex_home() / "bridge-turns" / f"{argv[1]}.job.json"
        elif argv:
            print("usage: codex_bridge.py --run-turn-file <job.json> | --run-turn <turn-id>", file=sys.stderr)
            return 2
        else:
            return 0
        name = job_path.name
        turn_id = name[: -len(".job.json")] if name.endswith(".job.json") else ""
        # Independent trusted root: never derive Codex home from argv.
        bridge = CodexBridge(codex_home=resolve_codex_home())
        if not _is_valid_turn_id(turn_id):
            return 1
        expected_job = bridge._job_path(turn_id)
        try:
            raw_arg = argv[1] if argv and argv[0] == "--run-turn-file" else str(job_path)
            has_parent_ref = ".." in Path(raw_arg).parts
            resolved_arg = os.path.realpath(raw_arg)
            resolved_expected = os.path.realpath(str(expected_job))
            lexical_arg = Path(os.path.abspath(raw_arg))
            lexical_expected = Path(os.path.abspath(str(expected_job)))
            # Reject `..` references, lexical aliases (including intermediate
            # symlinked directories) and any realpath divergence.
            same_path = (
                not has_parent_ref
                and lexical_arg == lexical_expected
                and resolved_arg == resolved_expected
            )
        except (OSError, ValueError):
            same_path = False
        if not same_path:
            # Foreign path: reject immediately. Never settle or delete the
            # trusted-root turn/job that merely shares this turn_id.
            return 1
        trusted_path = True
        return bridge._run_turn_file(job_path)
    except Exception:  # noqa: BLE001 - never leak tracebacks or leave the turn dangling
        if not trusted_path:
            return 1
        try:
            if _is_valid_turn_id(turn_id):
                if bridge is None:
                    bridge = CodexBridge(codex_home=resolve_codex_home())
                bridge._settle_failed_turn_by_turn_id(turn_id, "Codex worker terminated unexpectedly.")
                bridge._remove_job_file(turn_id)
        except Exception:  # noqa: BLE001 - worker must still exit cleanly
            return 1
        return 1


if __name__ == "__main__":
    raise SystemExit(_worker_main(sys.argv[1:]))


__all__ = [
    "CODEX_DB_NAME",
    "CODEX_VERSION_TIMEOUT_SEC",
    "DEFAULT_SANDBOX_MODE",
    "DEFAULT_TOOL_WAIT_TIMEOUT_SEC",
    "MAX_TOOL_WAIT_TIMEOUT_SEC",
    "PENDING_PREFIX",
    "SANDBOX_MODES",
    "STATE_FILE_NAME",
    "CodexBridge",
    "CodexBridgeError",
    "_is_pid_alive",
    "bind_session",
    "cleanup_sessions",
    "create_session",
    "delete_session",
    "ensure_daemon",
    "get_binding",
    "get_daemon_status",
    "get_provider_policy",
    "health",
    "list_models",
    "list_sessions",
    "list_workspaces",
    "normalize_workspace_path",
    "resolve_codex_bin",
    "resolve_codex_home",
    "send_task",
    "set_provider_policy",
    "set_session_model",
    "unarchive_session",
    "wait_session",
    "workspace_key",
    "workspace_name",
]
