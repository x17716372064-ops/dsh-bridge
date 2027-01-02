"""Isolated unit tests for the Codex backend bridge.

Everything runs inside a temporary CODEX_HOME. The fake CLI is a local Python
script (wrapped in .cmd on Windows); no real codex binary or ~/.codex data is
read or written.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parent.parent / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_bridge  # noqa: E402
import codex_daemon  # noqa: E402
from codex_bridge import CodexBridge, CodexBridgeError  # noqa: E402

REAL_THREAD = "11111111-1111-4111-8111-111111111111"
OTHER_THREAD = "22222222-2222-4222-8222-222222222222"
ARCHIVED_THREAD = "33333333-3333-4333-8333-333333333333"
SLASH_MODEL = "ccs-coco-0-04/gpt-6.3-astra"
ALT_MODEL = "gpt-5-codex"

THREAD_COLUMNS = (
    "id", "cwd", "title", "name", "model_provider", "model", "reasoning_effort",
    "sandbox_policy", "tokens_used", "updated_at_ms", "archived", "preview",
    "first_user_message",
)

FAKE_CODEX = r'''
import json
import os
from pathlib import Path
import sqlite3
import sys
import time


def append_log(entry):
    path = os.environ.get("FAKE_CODEX_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def value_after(args, flag):
    try:
        return args[args.index(flag) + 1]
    except (ValueError, IndexError):
        return None


args = sys.argv[1:]
if args and args[0] == "--version":
    append_log({"kind": "version", "argv": args})
    print("codex-cli 0.123.4")
    sys.exit(0)

if args and args[0] == "delete":
    append_log({"kind": "delete", "argv": args})
    failure = int(os.environ.get("FAKE_CODEX_DELETE_EXIT", "0") or "0")
    if failure:
        sys.stderr.write("fake codex delete failure\n")
        sys.stderr.flush()
        sys.exit(failure)
    db = Path(os.environ.get("CODEX_HOME", "")) / "state_5.sqlite"
    if db.exists() and os.environ.get("FAKE_CODEX_DELETE_LEAVE_DB") != "1":
        try:
            connection = sqlite3.connect(db)
            connection.execute("UPDATE threads SET archived = 1 WHERE id = ?", (args[1] if len(args) > 1 else "",))
            connection.commit()
            connection.close()
        except sqlite3.Error:
            pass
    sys.exit(0)

stdin_text = sys.stdin.read() if args and args[0] == "exec" else ""
if args[:2] == ["exec", "resume"]:
    kind = "resume"
    thread_id = args[2] if len(args) > 2 else os.environ.get("FAKE_CODEX_THREAD_ID", "")
else:
    kind = "exec"
    thread_id = os.environ.get("FAKE_CODEX_THREAD_ID", "")
append_log({"kind": kind, "argv": args, "stdin": stdin_text, "cwd": os.getcwd()})

exit_code = int(os.environ.get("FAKE_CODEX_EXIT", "0") or "0")
if exit_code:
    sys.stderr.write("fake codex exec failure\n")
    sys.stderr.flush()
    sys.exit(exit_code)

if os.environ.get("FAKE_CODEX_SKIP_THREAD") != "1":
    print(json.dumps({"type": "thread.started", "thread_id": thread_id}), flush=True)
marker = os.environ.get("FAKE_CODEX_STARTED")
if marker:
    Path(marker).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(float(os.environ.get("FAKE_CODEX_SLEEP", "0") or "0"))
if os.environ.get("FAKE_CODEX_FAIL_EVENT") == "1":
    print(json.dumps({"type": "turn.failed", "error": {"message": "fake turn failed"}}), flush=True)
else:
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "event message"}}), flush=True)
out = value_after(args, "-o")
if out and os.environ.get("FAKE_CODEX_SKIP_OUT") != "1":
    Path(out).write_text("Final answer from fake.", encoding="utf-8")
sys.exit(0)
'''

DEFAULT_CATALOG = {
    "models": [
        {
            "slug": SLASH_MODEL,
            "display_name": "GPT 6.3 Astra",
            "default_reasoning_level": "medium",
            "supported_reasoning_levels": [
                {"effort": "low", "name": "Low"},
                {"effort": "medium", "name": "Medium"},
                {"effort": "high", "name": "High"},
            ],
            "api_key": "catalog-secret-key",
            "base_url": "https://catalog-secret.invalid",
            "env_key": "CATALOG_SECRET_ENV",
        },
        {
            "id": ALT_MODEL,
            "display_name": "GPT-5 Codex",
            "provider": "openai",
            "default_reasoning_level": "high",
            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
        },
    ]
}

DEFAULT_CONFIG = f'''\
model = "{SLASH_MODEL}"
model_provider = "ccs"
model_reasoning_effort = "medium"
model_catalog_json = "cc-switch-model-catalog.json"
api_key = "config-secret-key"

[model_providers.ccs]
base_url = "https://config-secret.invalid"
env_key = "CONFIG_SECRET_ENV"
'''


def thread_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": REAL_THREAD,
        "cwd": str(Path.home()),
        "title": "Title",
        "name": "",
        "model_provider": "openai",
        "model": ALT_MODEL,
        "reasoning_effort": "high",
        "sandbox_policy": "read-only",
        "tokens_used": 123,
        "updated_at_ms": 1_000,
        "archived": 0,
        "preview": "",
        "first_user_message": "Preview text\nignored",
    }
    row.update(overrides)
    return row


class CodexBridgeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tempdir = tempfile.TemporaryDirectory(prefix="codex-bridge-test-")
        self.addCleanup(self._tempdir.cleanup)
        self.root = Path(self._tempdir.name)
        self.home = self.root / "codex-home"
        self.home.mkdir()
        self.workspace = self.root / "Project Alpha"
        self.workspace.mkdir()
        self.log_path = self.root / "fake-codex.jsonl"
        self.fake_script = self.root / "fake_codex.py"
        self.fake_script.write_text(
            "#!" + sys.executable + "\n" + FAKE_CODEX,
            encoding="utf-8",
        )
        if os.name == "nt":
            self.fake_bin = self.root / "fake_codex.cmd"
            self.fake_bin.write_text(
                '@echo off\r\n"' + sys.executable + '" "' + str(self.fake_script) + '" %*\r\n',
                encoding="utf-8",
            )
        else:
            self.fake_bin = self.fake_script
            self.fake_script.chmod(0o755)

        self.write_default_catalog()
        self._base_env = mock.patch.dict(
            os.environ,
            {
                "DSH_BRIDGE_CODEX_HOME": str(self.home),
                "DSH_BRIDGE_CODEX_BIN": str(self.fake_bin),
                "CODEX_HOME": str(self.home),
                "FAKE_CODEX_LOG": str(self.log_path),
                "FAKE_CODEX_THREAD_ID": REAL_THREAD,
                "PYTHONIOENCODING": "utf-8",
            },
        )
        self._base_env.start()
        self.addCleanup(self._base_env.stop)
        self.bridge = CodexBridge(codex_home=self.home, codex_bin=self.fake_bin)
        self._active_sessions: list[str] = []
        self.addCleanup(self._drain_sessions)

    # ----- fixtures ---------------------------------------------------------
    def write_default_catalog(self) -> None:
        (self.home / "config.toml").write_text(DEFAULT_CONFIG, encoding="utf-8")
        (self.home / "cc-switch-model-catalog.json").write_text(
            json.dumps(DEFAULT_CATALOG, ensure_ascii=False), encoding="utf-8"
        )

    def make_home(self, name: str) -> Path:
        home = self.root / name
        home.mkdir()
        return home

    def seed_db(
        self,
        rows: list[dict[str, object]],
        *,
        home: Path | None = None,
        wal: bool = False,
    ) -> sqlite3.Connection | None:
        home = self.home if home is None else home
        db_path = home / "state_5.sqlite"
        for suffix in ("", "-wal", "-shm", "-journal"):
            candidate = Path(str(db_path) + suffix)
            if candidate.exists():
                candidate.unlink()
        connection = sqlite3.connect(db_path)
        if wal:
            connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(
            "CREATE TABLE threads ("
            "id TEXT PRIMARY KEY, cwd TEXT, title TEXT, name TEXT, "
            "model_provider TEXT, model TEXT, reasoning_effort TEXT, "
            "sandbox_policy TEXT, tokens_used INTEGER, updated_at_ms INTEGER, "
            "archived INTEGER, preview TEXT, first_user_message TEXT)"
        )
        placeholders = ", ".join("?" for _ in THREAD_COLUMNS)
        for row in rows:
            connection.execute(
                "INSERT INTO threads (" + ", ".join(THREAD_COLUMNS) + ") VALUES (" + placeholders + ")",
                [row.get(column) for column in THREAD_COLUMNS],
            )
        connection.commit()
        if wal:
            return connection
        connection.close()
        return None

    def read_log(self) -> list[dict[str, object]]:
        if not self.log_path.exists():
            return []
        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def assert_code(self, code: str, function, *args, **kwargs) -> CodexBridgeError:
        with self.assertRaises(CodexBridgeError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def wait_until(self, predicate, timeout: float = 6.0, message: str = "condition") -> object:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.02)
        self.fail("Timed out waiting for " + message)

    def start_turn(self, prompt: str, session_id: str | None = None, **kwargs) -> dict[str, object]:
        result = self.bridge.send_task(prompt, session_id, **kwargs)
        if isinstance(result.get("session_id"), str):
            self._active_sessions.append(result["session_id"])
        return result

    def _drain_sessions(self) -> None:
        for session_id in list(self._active_sessions):
            with contextlib.suppress(CodexBridgeError):
                self.bridge.wait_session(session_id, 15)

    def create_pending(self, *, bind: bool = False, title: str = "Pending", **kwargs) -> dict[str, object]:
        model = kwargs.pop("model", SLASH_MODEL)
        reasoning_effort = kwargs.pop("reasoning_effort", "high")
        result = self.bridge.create_session(
            str(self.workspace), title, model=model, reasoning_effort=reasoning_effort,
            bind=bind, **kwargs,
        )
        return result

    # ----- models and health ------------------------------------------------
    def test_list_models_prefers_config_catalog_preserves_slash_and_hides_secrets(self) -> None:
        fallback_dir = self.home / "model-catalogs"
        fallback_dir.mkdir()
        (fallback_dir / "fallback.json").write_text(
            json.dumps({"models": [{"id": "fallback-only", "supported_reasoning_levels": [{"effort": "low"}]}]}),
            encoding="utf-8",
        )
        models = self.bridge.list_models()
        by_id = {model["id"]: model for model in models}
        self.assertIn(SLASH_MODEL, by_id)
        self.assertNotIn("fallback-only", by_id)
        selected = by_id[SLASH_MODEL]
        self.assertEqual(selected["name"], "GPT 6.3 Astra")
        self.assertEqual(selected["provider"], "ccs")
        self.assertEqual([item["id"] for item in selected["reasoning_efforts"]], ["low", "medium", "high"])
        self.assertEqual(selected["default_reasoning_effort"], "medium")
        self.assertTrue(selected["is_default"])
        self.assertFalse(by_id[ALT_MODEL]["is_default"])
        dumped = json.dumps(models, ensure_ascii=False)
        for secret in ("secret-key", "secret.invalid", "SECRET_ENV", "api_key", "env_key", "base_url"):
            self.assertNotIn(secret, dumped)

    def test_list_models_falls_back_to_catalog_directory(self) -> None:
        home = self.make_home("fallback-home")
        fallback_dir = home / "model-catalogs"
        fallback_dir.mkdir()
        (fallback_dir / "a.json").write_text(
            json.dumps({"models": [{"id": "fallback-a", "default_reasoning_level": "low",
                                    "supported_reasoning_levels": [{"effort": "low"}]}]}),
            encoding="utf-8",
        )
        (fallback_dir / "b.json").write_text(
            json.dumps({"models": [{"slug": "provider/fallback-b", "display_name": "Fallback B",
                                    "supported_reasoning_levels": [{"effort": "high"}]}]}),
            encoding="utf-8",
        )
        (home / "config.toml").write_text(
            'model_catalog_json = "does-not-exist.json"\nmodel = "provider/fallback-b"\n'
            'model_reasoning_effort = "high"\napi_key = "never-print"\n',
            encoding="utf-8",
        )
        models = CodexBridge(codex_home=home, codex_bin=self.fake_bin).list_models()
        self.assertEqual({model["id"] for model in models}, {"fallback-a", "provider/fallback-b"})
        selected = next(model for model in models if model["id"] == "provider/fallback-b")
        self.assertTrue(selected["is_default"])
        self.assertEqual(selected["default_reasoning_effort"], "high")
        self.assertNotIn("never-print", json.dumps(models))

    def test_list_models_supports_provider_disambiguation(self) -> None:
        home = self.make_home("ambiguous-home")
        (home / "catalog.json").write_text(
            json.dumps({"models": [
                {"id": "shared-model", "provider": "provider-a",
                 "supported_reasoning_levels": [{"effort": "low"}]},
                {"id": "shared-model", "provider": "provider-b",
                 "supported_reasoning_levels": [{"effort": "high"}]},
            ]}),
            encoding="utf-8",
        )
        (home / "config.toml").write_text(
            'model = "shared-model"\nmodel_catalog_json = "catalog.json"\n', encoding="utf-8"
        )
        bridge = CodexBridge(codex_home=home, codex_bin=self.fake_bin)
        models = bridge.list_models()
        self.assertEqual({model["provider"] for model in models}, {"provider-a", "provider-b"})
        self.assert_code("MODEL_AMBIGUOUS", bridge.create_session, str(self.workspace), "Ambiguous",
                         model="shared-model")
        created = bridge.create_session(
            str(self.workspace), "Disambiguated", model="shared-model", provider="provider-b",
            reasoning_effort="high", bind=False,
        )
        self.assertEqual(created["model_provider"], "provider-b")

    def test_health_reports_version_and_db_readability_and_missing_binary(self) -> None:
        self.seed_db([thread_row()])
        health = self.bridge.health()
        self.assertTrue(health["ok"])
        self.assertEqual(health["version"], "codex-cli 0.123.4")
        self.assertEqual(health["codex_home"], str(self.home))
        self.assertIs(health["db_readable"], True)
        self.assertIn("version", [entry["kind"] for entry in self.read_log()])

        db_path = self.home / "state_5.sqlite"
        db_path.unlink()
        self.assertIs(self.bridge.health()["db_readable"], False)

        missing = self.root / "missing-codex.exe"
        with mock.patch.dict(os.environ, {"DSH_BRIDGE_CODEX_BIN": str(missing)}):
            self.assert_code("CODEX_NOT_FOUND", codex_bridge.health)
        missing_bridge = CodexBridge(codex_home=self.home, codex_bin=missing)
        self.assert_code("CODEX_NOT_FOUND", missing_bridge.health)
        with mock.patch.object(codex_bridge.shutil, "which", return_value=None), mock.patch.dict(
            os.environ, {"DSH_BRIDGE_CODEX_BIN": ""}
        ):
            self.assert_code("CODEX_NOT_FOUND", codex_bridge.resolve_codex_bin)

    # ----- read-only SQLite -------------------------------------------------
    def test_list_sessions_and_workspaces_read_db_without_writes(self) -> None:
        rows = [
            thread_row(id=REAL_THREAD, cwd=r"C:\Work\Alpha", title="Alpha legacy", updated_at_ms=1_000),
            thread_row(id=OTHER_THREAD, cwd=r"C:/work/alpha", title="", name="Alpha fallback",
                       model=SLASH_MODEL, model_provider="ccs", reasoning_effort="low",
                       updated_at_ms=2_000, preview="Preview only", first_user_message=""),
            thread_row(id=ARCHIVED_THREAD, cwd=r"C:\Work\Other", title="Archived", archived=1, updated_at_ms=3_000),
        ]
        for wal in (False, True):
            with self.subTest(wal=wal):
                connection = self.seed_db(rows, wal=wal)
                if connection is not None:
                    self.addCleanup(connection.close)
                db_path = self.home / "state_5.sqlite"
                before_names = sorted(path.name for path in self.home.iterdir())
                before_bytes = {
                    suffix: Path(str(db_path) + suffix).read_bytes()
                    for suffix in ("", "-wal", "-shm", "-journal")
                    if Path(str(db_path) + suffix).exists()
                }

                sessions = self.bridge.list_sessions()
                self.assertEqual([session["id"] for session in sessions], [OTHER_THREAD, REAL_THREAD])
                fallback = sessions[0]
                self.assertEqual(fallback["title"], "Alpha fallback")
                self.assertEqual(fallback["current_task_preview"], "Preview only")
                self.assertEqual(fallback["model"], SLASH_MODEL)
                self.assertEqual(fallback["model_provider"], "ccs")
                self.assertEqual(fallback["reasoning_effort"], "low")
                self.assertEqual(fallback["sandbox_mode"], "read-only")
                self.assertEqual(fallback["status"], "idle")
                self.assertEqual(fallback["updated_at"], 2_000)
                self.assertIsNone(fallback["token_usage"])
                self.assertEqual(sessions[1]["current_task_preview"], "Preview text")
                self.assertEqual([s["id"] for s in self.bridge.list_sessions("c:\\work\\ALPHA")],
                                 [OTHER_THREAD, REAL_THREAD])
                self.assertEqual(self.bridge.list_sessions(r"C:\Work\Other"), [])
                self.assert_code("INVALID_REQUEST", self.bridge.list_sessions, "")

                workspaces = self.bridge.list_workspaces()
                self.assertEqual(len(workspaces), 1)
                self.assertEqual(workspaces[0]["name"].lower(), "alpha")
                self.assertEqual(workspaces[0]["session_count"], 2)
                self.assertEqual(workspaces[0]["running_count"], 0)
                self.assertEqual(workspaces[0]["last_updated_at"], 2_000)
                self.assertEqual(codex_bridge.workspace_key(workspaces[0]["path"]), codex_bridge.workspace_key(r"C:\Work\Alpha"))

                after_names = sorted(path.name for path in self.home.iterdir())
                after_bytes = {
                    suffix: Path(str(db_path) + suffix).read_bytes()
                    for suffix in ("", "-wal", "-shm", "-journal")
                    if Path(str(db_path) + suffix).exists()
                }
                self.assertEqual(after_names, before_names)
                self.assertEqual(after_bytes, before_bytes)
                self.assertFalse((self.home / codex_bridge.STATE_FILE_NAME).exists())
                if connection is not None:
                    connection.close()

    def test_list_sessions_without_db_or_state_is_empty(self) -> None:
        self.assertEqual(self.bridge.list_sessions(), [])
        self.assertEqual(self.bridge.list_workspaces(), [])

    def test_empty_session_ids_and_prompts_are_rejected(self) -> None:
        self.assert_code("INVALID_REQUEST", self.bridge.send_task, "   ", None, False, 120)
        self.assert_code("INVALID_REQUEST", self.bridge.send_task, "hello", "", False, 120)
        self.assert_code("INVALID_REQUEST", self.bridge.wait_session, "", 0)
        self.assert_code("INVALID_REQUEST", self.bridge.set_session_model, "", ALT_MODEL)
        self.assert_code("INVALID_REQUEST", self.bridge.delete_session, "")
        self.assert_code("INVALID_REQUEST", self.bridge.bind_session, "")

    # ----- create, bind, model switching -----------------------------------
    def test_create_session_defaults_validates_and_persists_binding(self) -> None:
        config_before = (self.home / "config.toml").read_bytes()
        created = self.bridge.create_session(
            str(self.workspace), "  New Session  ", model=SLASH_MODEL,
            reasoning_effort="high",
        )
        session_id = created["session_id"]
        self.assertTrue(session_id.startswith(codex_bridge.PENDING_PREFIX))
        self.assertEqual(created["title"], "New Session")
        self.assertEqual(created["sandbox_mode"], "read-only")
        self.assertEqual(created["workspace"], codex_bridge.normalize_workspace_path(str(self.workspace.resolve())))
        self.assertEqual(created["model_provider"], "ccs")
        self.assertIs(created["bound"], True)
        self.assertEqual((self.home / "config.toml").read_bytes(), config_before)

        binding = self.bridge.get_binding()
        self.assertEqual(binding["default_session_id"], session_id)
        self.assertEqual(binding["default_workspace"], created["workspace"])
        self.assertEqual(CodexBridge(codex_home=self.home, codex_bin=self.fake_bin).get_binding(), binding)

        sessions = self.bridge.list_sessions()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["title"], "New Session")
        self.assertEqual(sessions[0]["status"], "idle")
        self.assertEqual(sessions[0]["model"], SLASH_MODEL)
        self.assertEqual(sessions[0]["reasoning_effort"], "high")
        self.assertEqual(sessions[0]["sandbox_mode"], "read-only")
        workspaces = self.bridge.list_workspaces()
        self.assertEqual(workspaces[0]["running_count"], 0)
        self.assertEqual(workspaces[0]["session_count"], 1)

        self.assert_code("INVALID_TITLE", self.bridge.create_session, str(self.workspace), " \n\t ")
        self.assert_code("WORKSPACE_NOT_FOUND", self.bridge.create_session, str(self.root / "missing"), "Title")
        self.assert_code("MODEL_NOT_FOUND", self.bridge.create_session, str(self.workspace), "Title",
                         model="missing-model")
        self.assert_code("REASONING_EFFORT_NOT_SUPPORTED", self.bridge.create_session,
                         str(self.workspace), "Title", model=SLASH_MODEL, reasoning_effort="extreme")
        self.assert_code("INVALID_REQUEST", self.bridge.create_session, str(self.workspace), "Title",
                         reasoning_effort="high")
        self.assert_code("INVALID_REQUEST", self.bridge.create_session, str(self.workspace), "Title",
                         sandbox_mode="everything")
        self.assert_code("MODEL_NOT_FOUND", self.bridge.create_session, str(self.workspace), "Title",
                         model=SLASH_MODEL, provider="wrong-provider")
        # Failed validation never created additional sessions.
        self.assertEqual(len(self.bridge.list_sessions()), 1)

        self.assert_code("WORKSPACE_MISMATCH", self.bridge.bind_session, session_id, str(self.root))
        self.assert_code("SESSION_NOT_FOUND", self.bridge.bind_session, "missing-session")
        unbound = self.bridge.bind_session(None)
        self.assertIsNone(unbound["default_workspace"])
        self.assertIsNone(unbound["default_session_id"])
        rebound = self.bridge.bind_session(session_id, str(self.workspace))
        self.assertEqual(rebound["default_session_id"], session_id)
        self.assert_code("INVALID_REQUEST", self.bridge.bind_session, None, str(self.workspace))

    def test_set_session_model_validates_live_catalog_and_updates_pending(self) -> None:
        created = self.create_pending(title="Model switch", bind=True)
        session_id = created["session_id"]
        switched = self.bridge.set_session_model(model=ALT_MODEL, reasoning_effort="low")
        self.assertEqual(switched["session_id"], session_id)
        self.assertEqual(switched["model_provider"], "openai")
        row = self.bridge.list_sessions()[0]
        self.assertEqual(row["model"], ALT_MODEL)
        self.assertEqual(row["model_provider"], "openai")
        self.assertEqual(row["reasoning_effort"], "low")
        self.assert_code("MODEL_NOT_FOUND", self.bridge.set_session_model, session_id, "missing-model")
        self.assert_code("REASONING_EFFORT_NOT_SUPPORTED", self.bridge.set_session_model, session_id,
                         ALT_MODEL, None, "medium")
        self.bridge.bind_session(None)
        self.assert_code("NO_BOUND_SESSION", self.bridge.set_session_model, None, ALT_MODEL)

    def test_set_session_model_rejects_pending_or_external_session_errors(self) -> None:
        self.assert_code("SESSION_NOT_FOUND", self.bridge.set_session_model, "missing-session", ALT_MODEL)
        self.assert_code("NO_BOUND_SESSION", self.bridge.set_session_model, None, ALT_MODEL)

    # ----- send / resume / wait --------------------------------------------
    def test_send_task_new_session_returns_immediately_uses_stdin_and_promotes_thread(self) -> None:
        created = self.create_pending(title="First turn", bind=True)
        placeholder = created["session_id"]
        prompt = 'hello "world"\nsecond line 中文'
        started = time.monotonic()
        with mock.patch.dict(os.environ, {"FAKE_CODEX_SLEEP": "1.5", "FAKE_CODEX_STARTED": str(self.root / "started")}):
            sent = self.start_turn(prompt)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 1.0)
            self.assertEqual(sent["session_id"], placeholder)
            self.assertEqual(sent["status"], "running")
            self.assertIsInstance(sent["turn_id"], str)
            self.assert_code("SESSION_BUSY", self.bridge.send_task, "second prompt", placeholder)
            self.assert_code("SESSION_BUSY", self.bridge.set_session_model, placeholder, ALT_MODEL)
            running = self.bridge.wait_session(placeholder, 0)
            self.assertEqual(running["status"], "running")
            self.assertIs(running["timed_out"], True)
            timed_out = CodexBridge(codex_home=self.home, codex_bin=self.fake_bin).wait_session(placeholder, 0.15)
            self.assertIs(timed_out["timed_out"], True)
            done = CodexBridge(codex_home=self.home, codex_bin=self.fake_bin).wait_session(placeholder, 10)
            self.assertEqual(done["session_id"], REAL_THREAD)
            self.assertEqual(done["status"], "idle")
            self.assertIs(done["completed"], True)
            self.assertFalse(done["timed_out"])
            self.assertEqual(done["last_assistant_message"], "Final answer from fake.")

        self.assertEqual(self.bridge.get_binding()["default_session_id"], REAL_THREAD)
        ids = [session["id"] for session in self.bridge.list_sessions()]
        self.assertEqual(ids, [REAL_THREAD])
        log = self.read_log()
        self.assertEqual([entry["kind"] for entry in log], ["exec"])
        entry = log[0]
        argv = entry["argv"]
        self.assertEqual(entry["stdin"], prompt)
        self.assertEqual(argv[:2], ["exec", "-C"])
        self.assertEqual(argv[2], created["workspace"])
        self.assertEqual(Path(str(entry["cwd"])).resolve(), Path(str(created["workspace"])).resolve())
        self.assertEqual(argv[3:5], ["--sandbox", "read-only"])
        self.assertIn("--json", argv)
        self.assertIn("-m", argv)
        self.assertEqual(argv[argv.index("-m") + 1], SLASH_MODEL)
        effort = [part for part in argv if isinstance(part, str) and part.startswith("model_reasoning_effort=")]
        self.assertEqual(len(effort), 1)
        self.assertIn("high", effort[0])
        self.assertEqual(argv[-1], "-")
        self.assertNotIn("resume", argv)
        expected_args = CodexBridge._build_command(
            "codex", "placeholder", True, "C:\\Work\\Alpha", "read-only", SLASH_MODEL, "high",
            Path("turn.out"),
        )
        self.assertIn('model_reasoning_effort="high"', expected_args)
        self.assertEqual(expected_args[-1], "-")

    def test_send_task_wait_true_returns_completion(self) -> None:
        self.create_pending(title="Wait true", bind=True)
        result = self.start_turn("quick prompt", wait=True, timeout_sec=10)
        self.assertEqual(result["status"], "idle")
        self.assertIs(result["completed"], True)
        self.assertEqual(result["session_id"], REAL_THREAD)
        self.assertEqual(result["last_assistant_message"], "Final answer from fake.")
        self.assertIsInstance(result["turn_id"], str)
        self.assertEqual(self.bridge.get_binding()["default_session_id"], REAL_THREAD)
        self.assertEqual(len([entry for entry in self.read_log() if entry["kind"] == "exec"]), 1)

    def test_send_task_resumes_existing_db_session_with_overrides(self) -> None:
        self.seed_db([
            thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Legacy session",
                       model=ALT_MODEL, model_provider="openai", reasoning_effort="low",
                       sandbox_policy="read-only", updated_at_ms=5_000),
        ])
        self.bridge.set_session_model(REAL_THREAD, model=SLASH_MODEL, reasoning_effort="high")
        sent = self.start_turn("review this", REAL_THREAD)
        self.assertEqual(sent["session_id"], REAL_THREAD)
        done = self.bridge.wait_session(REAL_THREAD, 10)
        self.assertIs(done["completed"], True)
        self.assertEqual(done["last_assistant_message"], "Final answer from fake.")
        log = [entry for entry in self.read_log() if entry["kind"] != "version"]
        self.assertEqual([entry["kind"] for entry in log], ["resume"])
        argv = log[0]["argv"]
        self.assertEqual(argv[:4], ["exec", "resume", REAL_THREAD, "--json"])
        self.assertNotIn("-C", argv)
        self.assertEqual(Path(str(log[0]["cwd"])).resolve(), self.workspace.resolve())
        self.assertEqual(argv[argv.index("-m") + 1], SLASH_MODEL)
        effort = [part for part in argv if isinstance(part, str) and part.startswith("model_reasoning_effort=")]
        self.assertEqual(len(effort), 1)
        self.assertIn("high", effort[0])
        sandbox = [part for part in argv if isinstance(part, str) and part.startswith("sandbox_mode=")]
        self.assertEqual(len(sandbox), 1)
        self.assertIn("read-only", sandbox[0])
        self.assertEqual(argv[-1], "-")
        self.assertEqual(log[0]["stdin"], "review this")
        row = self.bridge.list_sessions()[0]
        self.assertEqual(row["model"], SLASH_MODEL)
        self.assertEqual(row["model_provider"], "ccs")
        self.assertEqual(row["reasoning_effort"], "high")
        self.assertIsNone(self.bridge.get_binding()["default_session_id"])

    def test_wait_session_cross_process_and_merged_running_state(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="DB idle", updated_at_ms=5_000)])
        second_workspace = self.root / "Project Beta"
        second_workspace.mkdir()
        created = self.bridge.create_session(
            str(second_workspace), "Pending running", model=SLASH_MODEL, reasoning_effort="high", bind=True,
        )
        placeholder = created["session_id"]
        with mock.patch.dict(os.environ, {
            "FAKE_CODEX_SLEEP": "2.0",
            "FAKE_CODEX_STARTED": str(self.root / "started"),
            "FAKE_CODEX_THREAD_ID": OTHER_THREAD,
        }):
            sent = self.start_turn("long running prompt")
            self.assertEqual(sent["session_id"], placeholder)
            self.wait_until(
                lambda: self.bridge.get_binding()["default_session_id"] == OTHER_THREAD,
                message="pending session promotion",
            )
            other = CodexBridge(codex_home=self.home, codex_bin=self.fake_bin)
            sessions = other.list_sessions()
            by_id = {session["id"]: session for session in sessions}
            self.assertEqual(by_id[REAL_THREAD]["status"], "idle")
            running_session = by_id[OTHER_THREAD]
            self.assertEqual(running_session["title"], "Pending running")
            self.assertEqual(running_session["status"], "running")
            self.assertEqual(running_session["workspace"], created["workspace"])
            self.assertEqual(running_session["model"], SLASH_MODEL)
            workspaces = other.list_workspaces()
            running_group = next(item for item in workspaces if item["path"] == created["workspace"])
            self.assertEqual(running_group["running_count"], 1)
            self.assertEqual(running_group["session_count"], 1)
            timeout = other.wait_session(placeholder, 0.15)
            self.assertIs(timeout["timed_out"], True)
            self.assertEqual(timeout["status"], "running")

            env = os.environ.copy()
            env["WAIT_SESSION_ID"] = OTHER_THREAD
            script = "\n".join([
                "import json, os, sys",
                "sys.path.insert(0, " + repr(str(SERVER_DIR)) + ")",
                "from codex_bridge import CodexBridge",
                "bridge = CodexBridge(codex_home=os.environ['DSH_BRIDGE_CODEX_HOME'], "
                "codex_bin=os.environ['DSH_BRIDGE_CODEX_BIN'])",
                "print(json.dumps(bridge.wait_session(os.environ['WAIT_SESSION_ID'], 10), ensure_ascii=False))",
            ])
            completed_process = subprocess.run(
                [sys.executable, "-c", script], env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=25,
            )
            self.assertEqual(completed_process.returncode, 0, completed_process.stderr)
            payload = json.loads(completed_process.stdout.strip().splitlines()[-1])
            self.assertEqual(payload["session_id"], OTHER_THREAD)
            self.assertIs(payload["completed"], True)
            self.assertIs(payload["timed_out"], False)
            self.assertEqual(payload["last_assistant_message"], "Final answer from fake.")
            self.assertEqual(len(self.read_log()), 1)
            self.assertEqual(self.read_log()[0]["stdin"], "long running prompt")
        self.assert_code("SESSION_NOT_FOUND", self.bridge.wait_session, "missing-session", 0)
        self.assertEqual(self.bridge._wait_limit(3600), 120.0)
        self.assert_code("INVALID_REQUEST", self.bridge._wait_limit, "not-a-number")

    # ----- delete -----------------------------------------------------------
    def test_delete_session_guards_busy_bound_and_local_pending(self) -> None:
        bound = self.create_pending(title="Bound pending", bind=True)
        self.assert_code("SESSION_BOUND", self.bridge.delete_session, bound["session_id"])
        self.bridge.bind_session(None)
        removed = self.bridge.delete_session(bound["session_id"])
        self.assertEqual(removed["deleted_session_ids"], [bound["session_id"]])
        self.assertFalse([entry for entry in self.read_log() if entry["kind"] == "delete"])
        self.assertEqual(self.bridge.list_sessions(), [])

        busy = self.create_pending(title="Busy pending", bind=False)
        with mock.patch.dict(os.environ, {"FAKE_CODEX_SLEEP": "1.0"}):
            sent = self.start_turn("busy delete", busy["session_id"])
            self.assert_code("SESSION_BUSY", self.bridge.delete_session, sent["session_id"])
            self.bridge.wait_session(sent["session_id"], 10)
        deleted = self.bridge.delete_session(sent["session_id"])
        self.assertEqual(deleted["deleted_session_ids"], [REAL_THREAD])
        delete_logs = [entry for entry in self.read_log() if entry["kind"] == "delete"]
        self.assertEqual(len(delete_logs), 1)
        self.assertEqual(delete_logs[0]["argv"], ["delete", REAL_THREAD])
        self.assertEqual(self.bridge.list_sessions(), [])

        local = self.create_pending(title="Local only", bind=False)
        removed = self.bridge.delete_session(local["session_id"])
        self.assertEqual(removed["session_id"], local["session_id"])
        self.assertEqual(len([entry for entry in self.read_log() if entry["kind"] == "delete"]), 1)
        self.assertEqual(self.bridge.list_sessions(), [])

    def test_delete_landed_session_calls_codex_delete_and_cleans_state(self) -> None:
        self.seed_db([
            thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Delete me",
                       model=ALT_MODEL, model_provider="openai", archived=0),
        ])
        self.bridge.set_session_model(REAL_THREAD, model=SLASH_MODEL, reasoning_effort="low")
        self.assertEqual(len(self.bridge.list_sessions()), 1)
        result = self.bridge.delete_session(REAL_THREAD)
        self.assertEqual(result, {"ok": True, "session_id": REAL_THREAD, "deleted_session_ids": [REAL_THREAD]})
        log = [entry for entry in self.read_log() if entry["kind"] == "delete"]
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["argv"], ["delete", REAL_THREAD])
        self.assertEqual(self.bridge.list_sessions(), [])
        state = self.bridge._read_state()
        self.assertNotIn(REAL_THREAD, state["last_turn"])
        self.assertNotIn(REAL_THREAD, state["session_models"])
        self.assertNotIn(REAL_THREAD, state["pending_sessions"])
        self.assert_code("SESSION_NOT_FOUND", self.bridge.delete_session, REAL_THREAD)

    def test_delete_failure_restores_state_and_is_not_reported_as_success(self) -> None:
        self.seed_db([
            thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Keep me"),
        ])
        with mock.patch.dict(os.environ, {"FAKE_CODEX_DELETE_EXIT": "2"}):
            self.assert_code("INTERNAL_ERROR", self.bridge.delete_session, REAL_THREAD)
        state = self.bridge._read_state()
        self.assertEqual(state["last_turn"][REAL_THREAD]["status"], "idle")
        self.assertEqual([session["id"] for session in self.bridge.list_sessions()], [REAL_THREAD])

    def test_successful_delete_hides_a_native_row_left_behind_by_the_cli(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Native row")])
        with mock.patch.dict(os.environ, {"FAKE_CODEX_DELETE_LEAVE_DB": "1"}):
            result = self.bridge.delete_session(REAL_THREAD)
        self.assertEqual(result["deleted_session_ids"], [REAL_THREAD])
        connection = sqlite3.connect(self.home / "state_5.sqlite")
        try:
            count = connection.execute("SELECT COUNT(*) FROM threads WHERE id = ?", (REAL_THREAD,)).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(count, 1)
        self.assertEqual(self.bridge.list_sessions(), [])
        self.assertEqual(self.bridge.list_workspaces(), [])
        self.assert_code("SESSION_NOT_FOUND", self.bridge.bind_session, REAL_THREAD)
        self.assert_code("SESSION_NOT_FOUND", self.bridge.wait_session, REAL_THREAD, 0)

    # ----- detached worker lifecycle and orphan recovery -------------------
    def _write_turn(self, session_id: str, turn: dict[str, object]) -> None:
        state = self.bridge._read_state()
        state["last_turn"][session_id] = turn
        self.bridge._write_state(state)

    def _finished_pid(self) -> int:
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        process.wait(timeout=10)
        return process.pid

    def test_send_task_spawns_detached_worker_with_pid_and_job_file(self) -> None:
        created = self.create_pending(title="Detached worker", bind=True)
        placeholder = created["session_id"]
        with mock.patch.dict(os.environ, {"FAKE_CODEX_SLEEP": "0.8"}):
            sent = self.start_turn("detached prompt")
            self.assertEqual(sent["status"], "running")
            state = self.bridge._read_state()
            turn = state["last_turn"][placeholder]
            worker_pid = turn["worker_pid"]
            self.assertIsInstance(worker_pid, int)
            self.assertGreater(worker_pid, 0)
            self.assertIsInstance(turn["worker_started_at"], int)
            job_path = self.home / "bridge-turns" / f"{turn['turn_id']}.job.json"
            self.wait_until(job_path.is_file, message="job file creation")
            job = json.loads(job_path.read_text(encoding="utf-8"))
            self.assertEqual(job["turn_id"], turn["turn_id"])
            self.assertEqual(job["prompt"], "detached prompt")
            self.assertNotIn("token", json.dumps(job).lower())
            self.assertNotIn("api_key", json.dumps(job).lower())
            self.wait_until(lambda: not job_path.exists(), timeout=12, message="job file cleanup")
            done = self.bridge.wait_session(placeholder, 10)
            self.assertEqual(done["status"], "idle")
            self.assertIs(done["completed"], True)
            self.assertEqual(done["last_assistant_message"], "Final answer from fake.")
            self.assertFalse(job_path.exists())

    def test_parent_exit_does_not_kill_detached_worker(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Survive parent")])
        env = os.environ.copy()
        env["FAKE_CODEX_SLEEP"] = "1.2"
        script = "\n".join([
            "import json, os, sys",
            "sys.path.insert(0, " + repr(str(SERVER_DIR)) + ")",
            "from codex_bridge import CodexBridge",
            "bridge = CodexBridge(codex_home=os.environ['DSH_BRIDGE_CODEX_HOME'], "
            "codex_bin=os.environ['DSH_BRIDGE_CODEX_BIN'])",
            "sent = bridge.send_task('survive parent exit', os.environ['PARENT_SESSION_ID'])",
            "state = bridge._read_state()",
            "print(json.dumps({'sent': sent, 'turn': state['last_turn'][os.environ['PARENT_SESSION_ID']]}))",
        ])
        env["PARENT_SESSION_ID"] = REAL_THREAD
        sender = subprocess.run(
            [sys.executable, "-c", script], env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=20,
        )
        self.assertEqual(sender.returncode, 0, sender.stderr)
        payload = json.loads(sender.stdout.strip().splitlines()[-1])
        self.assertEqual(payload["sent"]["status"], "running")
        worker_pid = payload["turn"]["worker_pid"]
        self.assertIsInstance(worker_pid, int)
        self.assertTrue(codex_bridge._is_pid_alive(worker_pid))
        done = self.bridge.wait_session(REAL_THREAD, 15)
        self.assertEqual(done["status"], "idle")
        self.assertIs(done["completed"], True)
        self.assertEqual(done["last_assistant_message"], "Final answer from fake.")
        self.assertFalse(codex_bridge._is_pid_alive(worker_pid))
        self.assertFalse((self.home / "bridge-turns" / f"{payload['turn']['turn_id']}.job.json").exists())

    def test_orphan_running_with_dead_worker_pid_is_recovered(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Orphan")])
        dead_pid = self._finished_pid()
        turn_id = "44444444-4444-4444-8444-444444444444"
        job_path = self.home / "bridge-turns" / f"{turn_id}.job.json"
        job_path.parent.mkdir(parents=True, exist_ok=True)
        job_path.write_text('{"turn_id": "' + turn_id + '"}\n', encoding="utf-8")
        self._write_turn(REAL_THREAD, {
            "turn_id": turn_id, "status": "running", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
            "worker_pid": dead_pid, "worker_started_at": codex_bridge._now_ms(),
        })
        sessions = self.bridge.list_sessions()
        self.assertEqual(sessions[0]["status"], "idle")
        state = self.bridge._read_state()
        self.assertEqual(state["last_turn"][REAL_THREAD]["status"], "failed")
        self.assertEqual(state["last_turn"][REAL_THREAD]["error"], "WORKER_EXITED_UNEXPECTEDLY")
        self.assertIsNotNone(state["last_turn"][REAL_THREAD]["finished_at"])
        self.assertFalse(job_path.exists())
        self.assertNotEqual(self.bridge.send_task("retry after orphan", REAL_THREAD)["status"], "failed")
        self.bridge.wait_session(REAL_THREAD, 10)

    def test_orphan_running_without_pid_is_recovered_after_stale_after_sec(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Legacy orphan")])
        self._write_turn(REAL_THREAD, {
            "turn_id": "legacy-turn", "status": "running",
            "started_at": codex_bridge._now_ms() - 3_600_000, "finished_at": None,
            "last_assistant_message": "", "error": None, "returncode": None,
        })
        marked = self.bridge.wait_session(REAL_THREAD, 0)
        self.assertEqual(marked["status"], "idle")
        self.assertIs(marked["failed"], True)
        self.assertEqual(marked["error"], "ORPHAN_RUNNING_RECOVERED")
        state = self.bridge._read_state()
        self.assertEqual(state["last_turn"][REAL_THREAD]["status"], "failed")
        self.assertEqual(state["last_turn"][REAL_THREAD]["error"], "ORPHAN_RUNNING_RECOVERED")
        self.assertIsNotNone(state["last_turn"][REAL_THREAD]["finished_at"])
        # A stale legacy record also must not block a new send_task.
        self._write_turn(REAL_THREAD, {
            "turn_id": "legacy-turn-2", "status": "running",
            "started_at": codex_bridge._now_ms() - 3_600_000, "finished_at": None,
            "last_assistant_message": "", "error": None, "returncode": None,
        })
        self.assertEqual(self.start_turn("send after legacy orphan", REAL_THREAD)["status"], "running")
        self.bridge.wait_session(REAL_THREAD, 10)

    def test_fresh_legacy_running_without_pid_is_not_reclaimed(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Fresh")])
        self._write_turn(REAL_THREAD, {
            "turn_id": "fresh-turn", "status": "running", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
        })
        self.assertEqual(self.bridge.list_sessions()[0]["status"], "running")
        self.assert_code("SESSION_BUSY", self.bridge.send_task, "still running", REAL_THREAD)
        self.assertEqual(self.bridge._read_state()["last_turn"][REAL_THREAD]["status"], "running")

    def test_permission_error_is_treated_as_alive_and_not_reclaimed(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Alive")])
        self._write_turn(REAL_THREAD, {
            "turn_id": "alive-turn", "status": "running", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
            "worker_pid": 424242, "worker_started_at": codex_bridge._now_ms(),
        })
        with mock.patch.object(codex_bridge, "_posix_pid_alive", side_effect=PermissionError("denied")), \
                mock.patch.object(codex_bridge, "_windows_pid_alive", side_effect=PermissionError("denied")):
            self.assertIs(codex_bridge._is_pid_alive(424242), True)
        with mock.patch.object(codex_bridge, "_is_pid_alive", side_effect=PermissionError("denied")):
            self.assertEqual(self.bridge.list_sessions()[0]["status"], "running")
            self.assertEqual(self.bridge.wait_session(REAL_THREAD, 0)["status"], "running")
            self.assert_code("SESSION_BUSY", self.bridge.send_task, "busy", REAL_THREAD)
        self.assertEqual(self.bridge._read_state()["last_turn"][REAL_THREAD]["status"], "running")

    def test_spawn_failure_settles_failed_and_cleans_job_file(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Spawn fail")])
        with mock.patch.object(CodexBridge, "_spawn_worker", side_effect=OSError("spawn refused")):
            error = self.assert_code("INTERNAL_ERROR", self.bridge.send_task, "will fail", REAL_THREAD)
        self.assertIn("Unable to start detached worker", error.message)
        state = self.bridge._read_state()
        turn = state["last_turn"][REAL_THREAD]
        self.assertEqual(turn["status"], "failed")
        self.assertIn("spawn refused", turn["error"])
        self.assertIsNotNone(turn["finished_at"])
        self.assertFalse(list((self.home / "bridge-turns").glob("*.job.json")))
        self.assertEqual(self.bridge.list_sessions()[0]["status"], "idle")
        self.assertEqual(self.start_turn("retry succeeds", REAL_THREAD)["status"], "running")
        self.assertEqual(self.bridge.wait_session(REAL_THREAD, 10)["status"], "idle")

    def test_turn_id_race_skips_reclaim_when_new_turn_replaced_record(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Race")])
        self._write_turn(REAL_THREAD, {
            "turn_id": "old-turn", "status": "running", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
            "worker_pid": 424242, "worker_started_at": codex_bridge._now_ms(),
        })
        real_is_alive = codex_bridge._is_pid_alive
        def race_probe(pid):
            alive = real_is_alive(pid)
            if pid == 424242:
                # Simulate a new turn replacing the record between probe and persist.
                state = self.bridge._read_state()
                state["last_turn"][REAL_THREAD] = {
                    "turn_id": "new-turn", "status": "running", "started_at": codex_bridge._now_ms(),
                    "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
                    "worker_pid": os.getpid(), "worker_started_at": codex_bridge._now_ms(),
                }
                self.bridge._write_state(state)
            return alive
        with mock.patch.object(codex_bridge, "_is_pid_alive", side_effect=race_probe):
            self.assertFalse(self.bridge._reclaim_dead_turn(REAL_THREAD))
        turn = self.bridge._read_state()["last_turn"][REAL_THREAD]
        self.assertEqual(turn["turn_id"], "new-turn")
        self.assertEqual(turn["status"], "running")
        self.assertIsNone(turn["finished_at"])

    def test_delete_session_recovers_dead_worker_before_deleting(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Delete orphan")])
        self._write_turn(REAL_THREAD, {
            "turn_id": "dead-turn", "status": "running", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
            "worker_pid": self._finished_pid(), "worker_started_at": codex_bridge._now_ms(),
        })
        result = self.bridge.delete_session(REAL_THREAD)
        self.assertEqual(result["deleted_session_ids"], [REAL_THREAD])

    # ----- R2 counterfactuals: starting, job security, identity, legacy locks
    def test_starting_commit_failure_never_spawns_worker_or_writes_job(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Starting fail")])
        real_write = self.bridge._write_state
        calls = {"count": 0}
        def fail_first_write(state):
            calls["count"] += 1
            if calls["count"] == 1:
                raise CodexBridgeError("STATE_WRITE_FAILED", "simulated starting commit failure")
            return real_write(state)
        with mock.patch.object(CodexBridge, "_spawn_worker", side_effect=AssertionError("must not spawn")) as spawn, \
                mock.patch.object(CodexBridge, "_write_state", side_effect=fail_first_write):
            self.assert_code("STATE_WRITE_FAILED", self.bridge.send_task, "never run", REAL_THREAD)
        spawn.assert_not_called()
        self.assertNotIn(REAL_THREAD, self.bridge._read_state()["last_turn"])
        turns = self.home / "bridge-turns"
        self.assertEqual(list(turns.glob("*.job.json")) if turns.exists() else [], [])
        self.assertEqual(self.start_turn("after failed commit", REAL_THREAD)["status"], "running")
        self.assertEqual(self.bridge.wait_session(REAL_THREAD, 10)["status"], "idle")

    def test_starting_state_is_visible_before_spawn_and_canceled_turn_is_not_claimed(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Canceled starting")])
        observed: dict[str, object] = {}
        real_spawn = CodexBridge._spawn_worker
        def cancel_while_starting(bridge_self, job_path):
            state = bridge_self._read_state()
            turn = state["last_turn"][REAL_THREAD]
            observed["status"] = turn["status"]
            observed["job_exists"] = job_path.is_file()
            observed["job"] = json.loads(job_path.read_text(encoding="utf-8"))
            # Cancel/replace the turn while it is still "starting".
            state["last_turn"][REAL_THREAD] = {
                "turn_id": "44444444-4444-4444-8444-444444444444",
                "status": "failed", "started_at": codex_bridge._now_ms(), "finished_at": codex_bridge._now_ms(),
                "last_assistant_message": "", "error": "canceled", "returncode": None,
            }
            bridge_self._write_state(state)
            return real_spawn(bridge_self, job_path)
        with mock.patch.object(CodexBridge, "_spawn_worker", autospec=True, side_effect=cancel_while_starting):
            self.assert_code("INTERNAL_ERROR", self.bridge.send_task, "cancel me", REAL_THREAD)
        self.assertEqual(observed["status"], "starting")
        self.assertIs(observed["job_exists"], True)
        job = observed["job"]
        self.assertEqual(set(job), {"version", "turn_id", "session_id", "prompt"})
        self.assertNotIn("args", job)
        self.assertNotIn("output_path", job)
        self.assertFalse(list((self.home / "bridge-turns").glob("*.job.json")))
        # The canceled turn must remain failed and the codex CLI never ran.
        self.assertEqual(self.bridge._read_state()["last_turn"][REAL_THREAD]["turn_id"], "44444444-4444-4444-8444-444444444444")
        self.assertEqual(self.bridge._read_state()["last_turn"][REAL_THREAD]["status"], "failed")
        self.assertEqual([entry for entry in self.read_log() if entry["kind"] in ("exec", "resume")], [])

    def test_worker_refuses_job_with_foreign_turn_id_or_prebuilt_args(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Foreign job")])
        turn_id = "55555555-5555-4555-8555-555555555555"
        job_path = self.bridge._job_path(turn_id)
        job_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_turn(REAL_THREAD, {
            "turn_id": turn_id, "status": "running", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
            "worker_pid": os.getpid(), "worker_created_at": None,
        })
        for payload in (
            {"turn_id": "66666666-6666-4666-8666-666666666666", "session_id": REAL_THREAD, "prompt": "x"},
            {"turn_id": turn_id, "session_id": REAL_THREAD, "prompt": "x", "args": ["evil"]},
            {"turn_id": turn_id, "session_id": REAL_THREAD, "prompt": "x", "output_path": str(self.root / "evil.out")},
        ):
            job_path.write_text(json.dumps(payload), encoding="utf-8")
            with mock.patch.object(CodexBridge, "_run_turn", side_effect=AssertionError("must not execute")):
                self.assertEqual(self.bridge._run_turn_file(job_path), 1)
            self.assertFalse(job_path.exists())
        # The canonical turn is settled failed after the rejected job.
        self.assertEqual(self.bridge._read_state()["last_turn"][REAL_THREAD]["status"], "failed")
        self.assertEqual([entry for entry in self.read_log() if entry["kind"] in ("exec", "resume")], [])

    def test_worker_rejects_non_canonical_turn_path_and_cleans_corrupt_job(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Corrupt job")])
        self.assertFalse(codex_bridge._is_valid_turn_id("../escape"))
        self.assertFalse(codex_bridge._is_valid_turn_id("not-a-uuid"))
        self.assert_code("INVALID_REQUEST", self.bridge._job_path, "../escape")
        turn_id = "77777777-7777-4777-8777-777777777777"
        job_path = self.bridge._job_path(turn_id)
        job_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_turn(REAL_THREAD, {
            "turn_id": turn_id, "status": "starting", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
            "worker_pid": None, "worker_started_at": None, "worker_create_time": None,
        })
        job_path.write_text("{not valid json", encoding="utf-8")
        self.assertEqual(self.bridge._run_turn_file(job_path), 1)
        self.assertFalse(job_path.exists())
        state = self.bridge._read_state()["last_turn"][REAL_THREAD]
        self.assertEqual(state["status"], "failed")
        self.assertIn("Worker job validation failed", state["error"])
        self.assertIsNotNone(state["finished_at"])
        self.assertEqual([entry for entry in self.read_log() if entry["kind"] in ("exec", "resume")], [])

    def test_worker_accepts_canonical_job_and_rebuilds_args_from_committed_state(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Rebuild")])
        turn_id = "88888888-8888-4888-8888-888888888888"
        job_path = self.bridge._job_path(turn_id)
        job_path.parent.mkdir(parents=True, exist_ok=True)
        job_path.write_text(json.dumps({"version": 2, "turn_id": turn_id, "session_id": REAL_THREAD, "prompt": "hello"}), encoding="utf-8")
        self._write_turn(REAL_THREAD, {
            "turn_id": turn_id, "status": "starting", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
            "worker_pid": None, "worker_started_at": None,
            "worker_create_time": None, "model": SLASH_MODEL, "reasoning_effort": "high",
            "sandbox_mode": "read-only", "workspace": str(self.workspace),
        })
        self.assertEqual(self.bridge._run_turn_file(job_path), 0)
        self.assertFalse(job_path.exists())
        state = self.bridge._read_state()["last_turn"][REAL_THREAD]
        self.assertEqual(state["status"], "idle")
        self.assertEqual(state["worker_pid"], os.getpid())
        self.assertIsInstance(state["worker_create_time"], int)
        self.assertIs(state["worker_claimed"], True)
        self.assertEqual(state["last_assistant_message"], "Final answer from fake.")
        log = [entry for entry in self.read_log() if entry["kind"] in ("exec", "resume")]
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["argv"][:3], ["exec", "resume", REAL_THREAD])
        self.assertIn(str(job_path.parent / f"{turn_id}.out"), log[0]["argv"])
        self.assertEqual(log[0]["stdin"], "hello")

    def test_worker_claims_only_matching_active_turn(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Claim")])
        for status, turn_id in (("failed", "99999999-9999-4999-8999-999999999999"), ("idle", "99999999-9999-4999-8999-999999999999")):
            self._write_turn(REAL_THREAD, {
                "turn_id": turn_id, "status": status, "started_at": codex_bridge._now_ms(),
                "finished_at": codex_bridge._now_ms(), "last_assistant_message": "", "error": None, "returncode": None,
                "worker_pid": os.getpid(),
            })
            self.assertEqual(self.bridge._claim_worker_turn(REAL_THREAD, turn_id), "inactive")
        self._write_turn(REAL_THREAD, {
            "turn_id": "99999999-9999-4999-8999-999999999999", "status": "starting",
            "started_at": codex_bridge._now_ms(), "finished_at": None, "last_assistant_message": "",
            "error": None, "returncode": None, "worker_pid": 987654,
        })
        self.assertEqual(self.bridge._claim_worker_turn(REAL_THREAD, "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"), "inactive")
        self.assertEqual(self.bridge._claim_worker_turn(REAL_THREAD, "99999999-9999-4999-8999-999999999999"), "duplicate")
        self._write_turn(REAL_THREAD, {
            "turn_id": "99999999-9999-4999-8999-999999999999", "status": "starting",
            "started_at": codex_bridge._now_ms(), "finished_at": None, "last_assistant_message": "",
            "error": None, "returncode": None, "worker_pid": None,
        })
        self.assertEqual(self.bridge._claim_worker_turn(REAL_THREAD, "99999999-9999-4999-8999-999999999999"), "claimed")
        claimed_turn = self.bridge._read_state()["last_turn"][REAL_THREAD]
        self.assertEqual(claimed_turn["status"], "running")
        self.assertEqual(claimed_turn["worker_pid"], os.getpid())
        self.assertEqual(self.bridge._claim_worker_turn(REAL_THREAD, "99999999-9999-4999-8999-999999999999"), "duplicate")
        # A running turn already claimed by a different PID is a duplicate.
        self._write_turn(REAL_THREAD, {
            "turn_id": "99999999-9999-4999-8999-999999999999", "status": "running",
            "started_at": codex_bridge._now_ms(), "finished_at": None, "last_assistant_message": "",
            "error": None, "returncode": None, "worker_pid": 987654,
        })
        self.assertEqual(self.bridge._claim_worker_turn(REAL_THREAD, "99999999-9999-4999-8999-999999999999"), "duplicate")

    def test_windows_wait_object_marks_exited_process_dead_even_with_exit_code_259(self) -> None:
        fake_kernel = mock.MagicMock()
        fake_kernel.OpenProcess.return_value = 1234
        fake_kernel.WaitForSingleObject.return_value = codex_bridge._WIN_WAIT_OBJECT_0
        with mock.patch.object(codex_bridge, "_windows_kernel32", return_value=fake_kernel):
            self.assertIs(codex_bridge._windows_pid_alive(4242), False)
        fake_kernel.WaitForSingleObject.assert_called_once_with(1234, 0)
        fake_kernel.CloseHandle.assert_called_once_with(1234)

        fake_kernel2 = mock.MagicMock()
        fake_kernel2.OpenProcess.return_value = 4321
        fake_kernel2.WaitForSingleObject.return_value = codex_bridge._WIN_WAIT_TIMEOUT
        with mock.patch.object(codex_bridge, "_windows_kernel32", return_value=fake_kernel2):
            self.assertIs(codex_bridge._windows_pid_alive(4242), True)
        self.assertFalse(hasattr(codex_bridge, "_WIN_STILL_ACTIVE"))

    def test_pid_create_time_mismatch_is_treated_as_pid_reuse(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="PID reuse")])
        self._write_turn(REAL_THREAD, {
            "turn_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "status": "running",
            "started_at": codex_bridge._now_ms(), "finished_at": None, "last_assistant_message": "",
            "error": None, "returncode": None, "worker_pid": os.getpid(),
            "worker_started_at": codex_bridge._now_ms(), "worker_create_time": 111,
        })
        with mock.patch.object(codex_bridge, "_is_pid_alive", return_value=True), \
                mock.patch.object(codex_bridge, "_process_create_time", return_value=222):
            self.assertIs(self.bridge._turn_is_dead(self.bridge._read_state()["last_turn"][REAL_THREAD]), True)
            self.assertIs(self.bridge._reclaim_dead_turn(REAL_THREAD), True)
        turn = self.bridge._read_state()["last_turn"][REAL_THREAD]
        self.assertEqual(turn["status"], "failed")
        self.assertEqual(turn["error"], "WORKER_EXITED_UNEXPECTEDLY")
        with mock.patch.object(codex_bridge, "_is_pid_alive", return_value=True), \
                mock.patch.object(codex_bridge, "_process_create_time", return_value=111):
            self._write_turn(REAL_THREAD, {
                "turn_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc", "status": "running",
                "started_at": codex_bridge._now_ms(), "finished_at": None, "last_assistant_message": "",
                "error": None, "returncode": None, "worker_pid": os.getpid(),
                "worker_started_at": codex_bridge._now_ms(), "worker_create_time": 111,
            })
            self.assertIs(self.bridge._turn_is_dead(self.bridge._read_state()["last_turn"][REAL_THREAD]), False)
            self.assertIs(self.bridge._reclaim_dead_turn(REAL_THREAD), False)

    def test_legacy_orphan_held_by_session_lock_is_not_reclaimed_by_list_sessions(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Legacy alive")])
        self._write_turn(REAL_THREAD, {
            "turn_id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd", "status": "running",
            "started_at": codex_bridge._now_ms() - 3_600_000, "finished_at": None,
            "last_assistant_message": "", "error": None, "returncode": None,
        })
        reservation = self.bridge._session_reservation(REAL_THREAD)
        self.assertTrue(reservation.acquire())
        try:
            self.assertEqual(self.bridge.list_sessions()[0]["status"], "running")
            self.assertEqual(self.bridge.wait_session(REAL_THREAD, 0)["status"], "running")
            self.assert_code("SESSION_BUSY", self.bridge.send_task, "blocked by live legacy turn", REAL_THREAD)
            self.assert_code("SESSION_BUSY", self.bridge.delete_session, REAL_THREAD)
            self.assertEqual(self.bridge._read_state()["last_turn"][REAL_THREAD]["status"], "running")
        finally:
            reservation.release()
        self.assertEqual(self.bridge.list_sessions()[0]["status"], "idle")
        turn = self.bridge._read_state()["last_turn"][REAL_THREAD]
        self.assertEqual(turn["status"], "failed")
        self.assertEqual(turn["error"], "ORPHAN_RUNNING_RECOVERED")
        self.assertIsNotNone(turn["finished_at"])

    def test_spawn_worker_requests_breakaway_and_falls_back_honestly(self) -> None:
        job_path = self.home / "bridge-turns" / "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee.job.json"
        job_path.parent.mkdir(parents=True, exist_ok=True)
        job_path.write_text("{}\n", encoding="utf-8")
        no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        base = no_window | new_group
        breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        fake_process = mock.MagicMock()
        fake_process.pid = 5555
        calls: list[dict[str, object]] = []
        def fake_popen(command, **kwargs):
            calls.append(dict(kwargs))
            if len(calls) == 1:
                raise OSError(5, "access denied")
            return fake_process
        with mock.patch.object(codex_bridge.os, "name", "nt"), \
                mock.patch.object(codex_bridge.subprocess, "Popen", side_effect=fake_popen), \
                mock.patch.object(codex_bridge, "_retain_detached_worker"):
            process, used_breakaway = self.bridge._spawn_worker(job_path)
        self.assertIs(process, fake_process)
        self.assertIs(used_breakaway, False)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["creationflags"], base | breakaway)
        self.assertEqual(calls[1]["creationflags"], base)
        for call in calls:
            self.assertTrue(call["creationflags"] & no_window)
            self.assertFalse(call["creationflags"] & detached)
            self.assertIs(call["stdin"], subprocess.DEVNULL)
            self.assertIs(call["stdout"], subprocess.DEVNULL)
            self.assertIs(call["stderr"], subprocess.DEVNULL)
            self.assertIs(call["close_fds"], True)
        calls.clear()
        def always_ok(command, **kwargs):
            calls.append(dict(kwargs))
            return fake_process
        with mock.patch.object(codex_bridge.os, "name", "nt"), \
                mock.patch.object(codex_bridge.subprocess, "Popen", side_effect=always_ok), \
                mock.patch.object(codex_bridge, "_retain_detached_worker"):
            _process, used_breakaway = self.bridge._spawn_worker(job_path)
        self.assertIs(used_breakaway, True)
        self.assertEqual(calls[0]["creationflags"], base | breakaway)
        self.assertTrue(calls[0]["creationflags"] & no_window)
        self.assertFalse(calls[0]["creationflags"] & detached)

    def test_run_turn_uses_create_no_window_for_codex_on_windows(self) -> None:
        no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        fake_process = mock.MagicMock()
        fake_process.stdin = io.StringIO()
        fake_process.stdout = io.StringIO()
        fake_process.stderr = io.StringIO()
        fake_process.wait.return_value = 0
        fake_process.poll.return_value = 0
        captured: dict[str, object] = {}
        def fake_popen(args, **kwargs):
            captured.update(kwargs)
            return fake_process
        output_path = self.root / "turn.out"
        reservation = mock.MagicMock()
        with mock.patch.object(codex_bridge.os, "name", "nt"), \
                mock.patch.object(codex_bridge.subprocess, "Popen", side_effect=fake_popen), \
                mock.patch.object(CodexBridge, "_record_codex_pid"), \
                mock.patch.object(CodexBridge, "_clear_codex_pid"), \
                mock.patch.object(CodexBridge, "_finish_turn"):
            self.bridge._run_turn(
                REAL_THREAD, "ffffffff-ffff-4fff-8fff-ffffffffffff", "hello",
                ["codex", "exec", "-"], output_path, False, reservation,
            )
        self.assertIn("creationflags", captured)
        self.assertTrue(captured["creationflags"] & no_window)
        self.assertFalse(captured["creationflags"] & detached)
        # POSIX path must not receive Windows-only creation flags.
        captured.clear()
        fake_process.stdin = io.StringIO()
        fake_process.stdout = io.StringIO()
        fake_process.stderr = io.StringIO()
        with mock.patch.object(codex_bridge.os, "name", "posix"), \
                mock.patch.object(codex_bridge.subprocess, "Popen", side_effect=fake_popen), \
                mock.patch.object(CodexBridge, "_record_codex_pid"), \
                mock.patch.object(CodexBridge, "_clear_codex_pid"), \
                mock.patch.object(CodexBridge, "_finish_turn"):
            self.bridge._run_turn(
                REAL_THREAD, "ffffffff-ffff-4fff-8fff-ffffffffffff", "hello",
                ["codex", "exec", "-"], output_path, False, reservation,
            )
        self.assertNotIn("creationflags", captured)

    def test_wait_session_writes_state_only_when_reclaim_changes_it(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Budget")])
        # Live legacy record without pid: no state write on a zero-budget poll.
        self._write_turn(REAL_THREAD, {
            "turn_id": "12121212-1212-4212-8212-121212121212", "status": "running",
            "started_at": codex_bridge._now_ms(), "finished_at": None,
            "last_assistant_message": "", "error": None, "returncode": None,
        })
        real_write = self.bridge._write_state
        writes = {"count": 0}
        def counting_write(state):
            writes["count"] += 1
            return real_write(state)
        with mock.patch.object(CodexBridge, "_write_state", side_effect=counting_write):
            for _ in range(3):
                result = self.bridge.wait_session(REAL_THREAD, 0)
                self.assertEqual(result["status"], "running")
                self.assertIs(result["timed_out"], True)
            self.assertEqual(writes["count"], 0)
        # A stale legacy orphan is reclaimed exactly once, even across repeated polls.
        self._write_turn(REAL_THREAD, {
            "turn_id": "13131313-1313-4313-8313-131313131313", "status": "running",
            "started_at": codex_bridge._now_ms() - 3_600_000, "finished_at": None,
            "last_assistant_message": "", "error": None, "returncode": None,
        })
        writes["count"] = 0
        with mock.patch.object(CodexBridge, "_write_state", side_effect=counting_write):
            first = self.bridge.wait_session(REAL_THREAD, 0)
            self.assertIs(first["failed"], True)
            self.assertEqual(first["error"], "ORPHAN_RUNNING_RECOVERED")
            self.assertEqual(writes["count"], 1)
            for _ in range(2):
                again = self.bridge.wait_session(REAL_THREAD, 0)
                self.assertEqual(again["status"], "idle")
                self.assertIs(again["failed"], True)
            self.assertEqual(writes["count"], 1)

    # ----- R2 second rework: lock leak, duplicate claim, trusted root, budgets
    def test_send_task_path_validation_failure_releases_session_lock(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Path leak")])
        with mock.patch.object(CodexBridge, "_job_path", side_effect=CodexBridgeError("INVALID_REQUEST", "bad path")):
            self.assert_code("INVALID_REQUEST", self.bridge.send_task, "first", REAL_THREAD)
        # The session reservation must have been released: a retry is not BUSY.
        sent = self.start_turn("retry after path failure", REAL_THREAD)
        self.assertEqual(sent["status"], "running")
        done = self.bridge.wait_session(REAL_THREAD, 10)
        self.assertEqual(done["status"], "idle")
        self.assertIs(done["completed"], True)
        # Same guarantee when the output-path validation itself fails.
        with mock.patch.object(CodexBridge, "_output_path", side_effect=CodexBridgeError("INVALID_REQUEST", "bad out")):
            self.assert_code("INVALID_REQUEST", self.bridge.send_task, "second", REAL_THREAD)
        sent = self.start_turn("retry after out failure", REAL_THREAD)
        self.assertEqual(sent["status"], "running")
        self.bridge.wait_session(REAL_THREAD, 10)

    def test_duplicate_worker_exits_without_failing_turn_or_deleting_job(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Duplicate")])
        turn_id = "12121212-1212-4212-8212-121212121212"
        job_path = self.bridge._job_path(turn_id)
        job_path.parent.mkdir(parents=True, exist_ok=True)
        job_path.write_text(json.dumps({"version": 2, "turn_id": turn_id, "session_id": REAL_THREAD, "prompt": "hi"}), encoding="utf-8")
        # Another live PID already claimed this running turn.
        self._write_turn(REAL_THREAD, {
            "turn_id": turn_id, "status": "running", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
            "worker_pid": 987654, "worker_started_at": codex_bridge._now_ms(), "worker_create_time": 55,
            "worker_claimed": True, "model": SLASH_MODEL, "reasoning_effort": "high",
            "sandbox_mode": "read-only", "workspace": str(self.workspace),
        })
        with mock.patch.object(CodexBridge, "_run_turn", side_effect=AssertionError("must not execute")):
            self.assertEqual(self.bridge._run_turn_file(job_path), 0)
        turn = self.bridge._read_state()["last_turn"][REAL_THREAD]
        self.assertEqual(turn["status"], "running")
        self.assertEqual(turn["worker_pid"], 987654)
        self.assertIsNone(turn["error"])
        self.assertIsNone(turn["finished_at"])
        self.assertTrue(job_path.is_file())
        self.assertEqual([entry for entry in self.read_log() if entry["kind"] in ("exec", "resume")], [])

    def test_worker_lock_timeout_never_fails_turn_owned_by_another_worker(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Lock timeout")])
        turn_id = "13131313-1313-4313-8313-131313131313"
        job_path = self.bridge._job_path(turn_id)
        job_path.parent.mkdir(parents=True, exist_ok=True)
        job_path.write_text(json.dumps({"version": 2, "turn_id": turn_id, "session_id": REAL_THREAD, "prompt": "hi"}), encoding="utf-8")
        self._write_turn(REAL_THREAD, {
            "turn_id": turn_id, "status": "running", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
            "worker_pid": 987654, "worker_started_at": codex_bridge._now_ms(), "worker_create_time": 55,
            "worker_claimed": True, "model": SLASH_MODEL, "reasoning_effort": "high",
            "sandbox_mode": "read-only", "workspace": str(self.workspace),
        })
        # Somebody else (another worker) still holds the session reservation.
        # This call did NOT claim the turn, so it must exit 0 without failing
        # the live turn or deleting its job, even if worker_pid == our PID.
        other = self.bridge._session_reservation(REAL_THREAD)
        self.assertTrue(other.acquire())
        try:
            with mock.patch.object(codex_bridge, "WORKER_LOCK_TIMEOUT_SEC", 0.05):
                self.assertEqual(self.bridge._run_turn_file(job_path), 0)
            turn = self.bridge._read_state()["last_turn"][REAL_THREAD]
            self.assertEqual(turn["status"], "running")
            self.assertIsNone(turn["error"])
            self.assertTrue(job_path.is_file())
            # Even stamping our own PID without a claim made by this call must
            # not allow a lock-timeout branch to fail the turn or delete the job.
            state = self.bridge._read_state()
            state["last_turn"][REAL_THREAD]["worker_pid"] = os.getpid()
            self.bridge._write_state(state)
            with mock.patch.object(codex_bridge, "WORKER_LOCK_TIMEOUT_SEC", 0.05):
                self.assertEqual(self.bridge._run_turn_file(job_path), 0)
            turn = self.bridge._read_state()["last_turn"][REAL_THREAD]
            self.assertEqual(turn["status"], "running")
            self.assertIsNone(turn["error"])
            self.assertTrue(job_path.is_file())
        finally:
            other.release()

    def test_terminal_error_survives_first_finish_turn_failure(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Terminal error")])
        turn_id = "41414141-4141-4414-8414-414141414141"
        self._write_turn(REAL_THREAD, {
            "turn_id": turn_id, "status": "running", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
            "worker_pid": os.getpid(), "worker_claimed": True, "worker_create_time": None,
        })
        real_finish = CodexBridge._finish_turn
        calls = {"count": 0}
        def finish_fail_first(bridge_self, session_id, tid, status, failure, message, returncode, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("first settle write failed")
            return real_finish(bridge_self, session_id, tid, status, failure, message, returncode, **kwargs)
        with mock.patch.object(CodexBridge, "_record_codex_pid", return_value=False), \
                mock.patch.object(CodexBridge, "_finish_turn", autospec=True, side_effect=finish_fail_first):
            self.bridge._run_turn(
                REAL_THREAD, turn_id, "never send", [sys.executable, "-c", "import time; time.sleep(30)"],
                self.bridge._output_path(turn_id), False, mock.MagicMock(), "",
            )
        self.assertEqual(calls["count"], 2)
        turn = self.bridge._read_state()["last_turn"][REAL_THREAD]
        self.assertEqual(turn["status"], "failed")
        self.assertEqual(turn["error"], "CODEX_PID_RECORD_FAILED")

    def test_codex_home_env_with_dotdot_normalizes_and_dispatches(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Dotdot home")])
        with_dotdot = str(self.home / "sub" / "..")
        with mock.patch.dict(os.environ, {"DSH_BRIDGE_CODEX_HOME": with_dotdot}):
            normalized = codex_bridge.resolve_codex_home()
        self.assertEqual(normalized, Path(os.path.realpath(str(self.home))))
        self.assertNotIn("..", normalized.parts)
        self.create_pending(title="Dotdot home", bind=True)
        sent = self.start_turn("dispatch through normalized home")
        self.assertEqual(sent["status"], "running")
        done = self.bridge.wait_session(REAL_THREAD, 10)
        self.assertEqual(done["status"], "idle")
        self.assertIs(done["completed"], True)
        # Malicious `..` argv to _worker_main is still rejected.
        turn_id = "42424242-4242-4424-8424-424242424242"
        bad = str(self.home / "bridge-turns" / ".." / "bridge-turns" / f"{turn_id}.job.json")
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home), "DSH_BRIDGE_CODEX_HOME": str(self.home)}):
            self.assertNotEqual(codex_bridge._worker_main(["--run-turn-file", bad]), 0)

    def test_wait_session_zero_uses_nonspinning_state_lock_budget(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Zero budget")])
        turn_id = "14141414-1414-4414-8414-141414141414"
        self._write_turn(REAL_THREAD, {
            "turn_id": turn_id, "status": "running", "started_at": codex_bridge._now_ms() - 3_600_000,
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
        })
        # Hold only the state lock from another thread so the session lock is free.
        lock = self.bridge._session_reservation("__state_lock_holder__")
        self.assertIsNotNone(lock)
        release = threading.Event()
        acquired_flag = threading.Event()
        def hold_state_lock() -> None:
            with codex_bridge._exclusive_lock(self.bridge._state_lock_path, "state:" + self.bridge._home_key, 5.0):
                acquired_flag.set()
                release.wait(5.0)
        holder = threading.Thread(target=hold_state_lock, daemon=True)
        holder.start()
        self.assertTrue(acquired_flag.wait(3.0))
        try:
            started = time.monotonic()
            result = self.bridge.wait_session(REAL_THREAD, 0)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 1.0, "wait_session(0) must not block on the state lock")
            self.assertEqual(result["status"], "running")
            self.assertIs(result["timed_out"], True)
            self.assertEqual(self.bridge._read_state()["last_turn"][REAL_THREAD]["status"], "running")
        finally:
            release.set()
            holder.join(timeout=3.0)
        # Once the state lock is free, the same poll reclaims the stale orphan.
        done = self.bridge.wait_session(REAL_THREAD, 0)
        self.assertEqual(done["status"], "idle")
        self.assertIs(done["failed"], True)
        self.assertEqual(done["error"], "ORPHAN_RUNNING_RECOVERED")

    def test_posix_liveness_only_waitpids_the_exact_target_pid(self) -> None:
        calls: list[tuple[int, int]] = []
        real_kill = os.kill
        def fake_waitpid(pid, options):
            calls.append((pid, options))
            raise ChildProcessError("not our child")
        def fake_kill(pid, sig):
            if pid == 424242:
                raise ProcessLookupError("gone")
            return None
        with mock.patch.object(codex_bridge.os, "name", "posix"), \
                mock.patch.object(codex_bridge.sys, "platform", "darwin"), \
                mock.patch.object(codex_bridge.os, "waitpid", side_effect=fake_waitpid), \
                mock.patch.object(codex_bridge.os, "kill", side_effect=fake_kill):
            self.assertIs(codex_bridge._posix_pid_alive(424242), False)
            self.assertIs(codex_bridge._posix_pid_alive(777777), True)
        wnohang = getattr(os, "WNOHANG", 1)
        self.assertEqual(calls, [(424242, wnohang), (777777, wnohang)])
        for pid, _opts in calls:
            self.assertNotEqual(pid, -1)
        self.assertFalse(hasattr(codex_bridge, "_posix_reap_children"))

    def test_worker_main_uses_resolved_codex_home_not_argv_directory(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Root")])
        turn_id = "15151515-1515-4515-8515-151515151515"
        job_path = self.bridge._job_path(turn_id)
        job_path.parent.mkdir(parents=True, exist_ok=True)
        job_path.write_text(json.dumps({"turn_id": turn_id, "session_id": REAL_THREAD, "prompt": "hi"}), encoding="utf-8")
        self._write_turn(REAL_THREAD, {
            "turn_id": turn_id, "status": "starting", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
            "worker_pid": None, "worker_create_time": None, "model": SLASH_MODEL,
            "reasoning_effort": "high", "sandbox_mode": "read-only", "workspace": str(self.workspace),
        })
        # The env trust root is DSH_BRIDGE_CODEX_HOME/CODEX_HOME pointing at self.home.
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home), "DSH_BRIDGE_CODEX_HOME": str(self.home)}):
            self.assertEqual(codex_bridge._worker_main(["--run-turn-file", str(job_path)]), 0)
        self.assertEqual(self.bridge._read_state()["last_turn"][REAL_THREAD]["status"], "idle")
        # A job path under a different fake home must not execute.
        fake_home = self.root / "fake-codex-home"
        fake_jobs = fake_home / "bridge-turns"
        fake_jobs.mkdir(parents=True, exist_ok=True)
        fake_job = fake_jobs / f"{turn_id}.job.json"
        fake_job.write_text(json.dumps({"turn_id": turn_id, "session_id": REAL_THREAD, "prompt": "evil"}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home), "DSH_BRIDGE_CODEX_HOME": str(self.home)}), \
                mock.patch.object(CodexBridge, "_run_turn", side_effect=AssertionError("must not execute")):
            self.assertEqual(codex_bridge._worker_main(["--run-turn-file", str(fake_job)]), 1)
        self.assertEqual(len([entry for entry in self.read_log() if entry["kind"] in ("exec", "resume")]), 1)

    def test_worker_rejects_out_symlink_before_spawning_codex(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Out link")])
        turn_id = "16161616-1616-4616-8616-161616161616"
        out_path = self.bridge._output_path(turn_id)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_turn(REAL_THREAD, {
            "turn_id": turn_id, "status": "running", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
            "worker_pid": os.getpid(), "worker_create_time": None,
        })
        with mock.patch.object(codex_bridge, "_is_link_or_reparse", side_effect=lambda p: Path(p) == out_path):
            with mock.patch.object(codex_bridge.subprocess, "Popen", side_effect=AssertionError("codex must not spawn")):
                self.bridge._run_turn(
                    REAL_THREAD, turn_id, "hi", ["codex", "exec", "-"], out_path, False, mock.MagicMock(), "",
                )
        turn = self.bridge._read_state()["last_turn"][REAL_THREAD]
        self.assertEqual(turn["status"], "failed")
        self.assertIn("link", turn["error"].lower())

    def test_job_session_mismatch_fails_starting_turn_and_cleans_job(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Mismatch")])
        turn_id = "17171717-1717-4717-8717-171717171717"
        job_path = self.bridge._job_path(turn_id)
        job_path.parent.mkdir(parents=True, exist_ok=True)
        job_path.write_text(json.dumps({"turn_id": turn_id, "session_id": "wrong-session", "prompt": "hi"}), encoding="utf-8")
        self._write_turn(REAL_THREAD, {
            "turn_id": turn_id, "status": "starting", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
            "worker_pid": None, "worker_create_time": None,
        })
        with mock.patch.object(CodexBridge, "_run_turn", side_effect=AssertionError("must not execute")):
            self.assertEqual(self.bridge._run_turn_file(job_path), 1)
        turn = self.bridge._read_state()["last_turn"][REAL_THREAD]
        self.assertEqual(turn["status"], "failed")
        self.assertEqual(turn["error"], "JOB_SESSION_MISMATCH")
        self.assertFalse(job_path.exists())
        self.assertEqual([entry for entry in self.read_log() if entry["kind"] in ("exec", "resume")], [])

    def test_promoted_turn_records_origin_and_legacy_recovery_requires_origin_lock(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Promoted")])
        self._write_turn(REAL_THREAD, {
            "turn_id": "orig-turn", "status": "running", "started_at": 1,
            "last_assistant_message": "", "error": None,
        })
        promoted = self.bridge._promote_pending(REAL_THREAD, OTHER_THREAD, "orig-turn")
        self.assertEqual(promoted, OTHER_THREAD)
        state = self.bridge._read_state()
        turn = state["last_turn"][OTHER_THREAD]
        self.assertEqual(turn["origin_session_id"], REAL_THREAD)
        # Make it look like a stale legacy record with no worker_pid.
        turn["started_at"] = codex_bridge._now_ms() - 3_600_000
        turn["worker_pid"] = None
        turn["worker_create_time"] = None
        self.bridge._write_state(state)
        # Hold the ORIGIN session lock: list_sessions must not reclaim.
        origin_lock = self.bridge._session_reservation(REAL_THREAD)
        self.assertTrue(origin_lock.acquire())
        try:
            # OTHER_THREAD is not in DB/pending, so exercise the shared
            # reclaim path directly (the same one list_sessions uses).
            self.assertFalse(self.bridge._reclaim_dead_turn(OTHER_THREAD))
            self.assertEqual(self.bridge.wait_session(OTHER_THREAD, 0)["status"], "running")
            self.assertEqual(self.bridge._read_state()["last_turn"][OTHER_THREAD]["status"], "running")
        finally:
            origin_lock.release()
        self.assertTrue(self.bridge._reclaim_dead_turn(OTHER_THREAD))
        self.assertEqual(self.bridge.wait_session(OTHER_THREAD, 0)["status"], "idle")
        turn = self.bridge._read_state()["last_turn"][OTHER_THREAD]
        self.assertEqual(turn["status"], "failed")
        self.assertEqual(turn["error"], "ORPHAN_RUNNING_RECOVERED")

    # ----- R2 third rework: precise line-level counterfactuals --------------
    def _hold_session_lock(self, session_id: str):
        reservation = self.bridge._session_reservation(session_id)
        self.assertTrue(reservation.acquire())
        return reservation

    def test_same_pid_second_claim_is_duplicate(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Same PID claim")])
        turn_id = "21212121-2121-4212-8212-212121212121"
        self._write_turn(REAL_THREAD, {
            "turn_id": turn_id, "status": "starting", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
            "worker_pid": None, "worker_create_time": None,
        })
        self.assertEqual(self.bridge._claim_worker_turn(REAL_THREAD, turn_id), "claimed")
        first = self.bridge._read_state()["last_turn"][REAL_THREAD]
        self.assertEqual(first["status"], "running")
        self.assertEqual(first["worker_pid"], os.getpid())
        self.assertIs(first["worker_claimed"], True)
        self.assertIsInstance(first["worker_create_time"], int)
        # Same PID must NOT be able to claim the already-claimed turn twice.
        self.assertEqual(self.bridge._claim_worker_turn(REAL_THREAD, turn_id), "duplicate")
        second = self.bridge._read_state()["last_turn"][REAL_THREAD]
        self.assertEqual(second["status"], "running")
        self.assertEqual(second["worker_pid"], os.getpid())

    def test_worker_main_foreign_path_leaves_trusted_job_and_turn_untouched(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Foreign root")])
        turn_id = "22222222-2222-4222-8222-222222222222"
        job_path = self.bridge._job_path(turn_id)
        job_path.parent.mkdir(parents=True, exist_ok=True)
        job_payload = {"version": 2, "turn_id": turn_id, "session_id": REAL_THREAD, "prompt": "trusted"}
        job_path.write_text(json.dumps(job_payload), encoding="utf-8")
        self._write_turn(REAL_THREAD, {
            "turn_id": turn_id, "status": "running", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
            "worker_pid": 987654, "worker_claimed": True, "worker_create_time": 55,
        })
        fake_jobs = self.root / "foreign-home" / "bridge-turns"
        fake_jobs.mkdir(parents=True, exist_ok=True)
        fake_job = fake_jobs / f"{turn_id}.job.json"
        fake_job.write_text(json.dumps(job_payload), encoding="utf-8")
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home), "DSH_BRIDGE_CODEX_HOME": str(self.home)}), \
                mock.patch.object(CodexBridge, "_run_turn", side_effect=AssertionError("must not execute")):
            self.assertNotEqual(codex_bridge._worker_main(["--run-turn-file", str(fake_job)]), 0)
        # Trusted-root legal job and running turn must be completely intact.
        self.assertTrue(job_path.is_file())
        self.assertEqual(job_path.read_text(encoding="utf-8"), json.dumps(job_payload))
        turn = self.bridge._read_state()["last_turn"][REAL_THREAD]
        self.assertEqual(turn["status"], "running")
        self.assertEqual(turn["worker_pid"], 987654)
        self.assertIsNone(turn["error"])
        self.assertIsNone(turn["finished_at"])
        self.assertTrue(fake_job.is_file())

    def test_spawn_worker_env_propagates_explicit_codex_home(self) -> None:
        other_home = self.make_home("explicit-only-home")
        bridge = CodexBridge(codex_home=other_home, codex_bin=self.fake_bin)
        job_path = other_home / "bridge-turns" / "23232323-2323-4232-8232-232323232323.job.json"
        job_path.parent.mkdir(parents=True, exist_ok=True)
        job_path.write_text("{}\n", encoding="utf-8")
        env_without_override = {k: v for k, v in os.environ.items() if k not in ("DSH_BRIDGE_CODEX_HOME", "CODEX_HOME")}
        captured: dict[str, object] = {}
        fake_process = mock.MagicMock()
        fake_process.pid = 4321
        def fake_popen(command, **kwargs):
            captured.update(kwargs)
            return fake_process
        with mock.patch.dict(os.environ, env_without_override, clear=True), \
                mock.patch.object(codex_bridge.subprocess, "Popen", side_effect=fake_popen), \
                mock.patch.object(codex_bridge, "_retain_detached_worker"):
            bridge._spawn_worker(job_path)
        env = captured["env"]
        self.assertEqual(env["DSH_BRIDGE_CODEX_HOME"], str(other_home))
        self.assertEqual(env["CODEX_HOME"], str(other_home))

    def test_live_codex_pid_prevents_reclaim_even_when_worker_pid_dead(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Codex alive")])
        self._write_turn(REAL_THREAD, {
            "turn_id": "24242424-2424-4242-8242-242424242424", "status": "running",
            "started_at": codex_bridge._now_ms(), "finished_at": None, "last_assistant_message": "",
            "error": None, "returncode": None, "worker_pid": 424242, "worker_create_time": 11,
            "codex_pid": os.getpid(), "codex_create_time": None,
        })
        def fake_alive(pid):
            if pid == 424242:
                return False
            return True
        with mock.patch.object(codex_bridge, "_is_pid_alive", side_effect=fake_alive):
            self.assertFalse(self.bridge._reclaim_dead_turn(REAL_THREAD))
        turn = self.bridge._read_state()["last_turn"][REAL_THREAD]
        self.assertEqual(turn["status"], "running")
        self.assertIsNone(turn["error"])
        self.assertIsNone(turn["finished_at"])
        # Permission-uncertain codex probe also counts as alive.
        with mock.patch.object(codex_bridge, "_is_pid_alive", side_effect=[False, PermissionError("denied")]):
            self.assertFalse(self.bridge._reclaim_dead_turn(REAL_THREAD))
        self.assertEqual(self.bridge._read_state()["last_turn"][REAL_THREAD]["status"], "running")
        # Once both worker and codex are dead, reclaim proceeds.
        with mock.patch.object(codex_bridge, "_is_pid_alive", return_value=False):
            self.assertTrue(self.bridge._reclaim_dead_turn(REAL_THREAD))
        turn = self.bridge._read_state()["last_turn"][REAL_THREAD]
        self.assertEqual(turn["status"], "failed")
        self.assertEqual(turn["error"], "WORKER_EXITED_UNEXPECTEDLY")

    def test_run_turn_records_codex_pid_and_clears_it_on_completion(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Codex pid")])
        turn_id = "25252525-2525-4252-8252-252525252525"
        self._write_turn(REAL_THREAD, {
            "turn_id": turn_id, "status": "running", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
            "worker_pid": os.getpid(), "worker_claimed": True, "worker_create_time": 11,
        })
        observed: dict[str, object] = {}
        real_record = CodexBridge._record_codex_pid
        def spy_record(bridge_self, session_id, tid, process):
            ok = real_record(bridge_self, session_id, tid, process)
            observed["turn"] = bridge_self._read_state()["last_turn"][REAL_THREAD]
            return ok
        with mock.patch.object(CodexBridge, "_record_codex_pid", autospec=True, side_effect=spy_record):
            # Patch Popen with a fake child that reports a pid, while codex
            # execution itself is real enough to settle the turn.
            real_popen = subprocess.Popen
            def popen_with_pid(args, **kwargs):
                proc = real_popen(args, **kwargs)
                observed["real_pid"] = proc.pid
                return proc
            with mock.patch.object(codex_bridge.subprocess, "Popen", side_effect=popen_with_pid):
                self.bridge._run_turn(
                    REAL_THREAD, turn_id, "hi", [sys.executable, "-c", "import sys; sys.stdout.write('{\"type\": \"item.completed\", \"item\": {\"type\": \"agent_message\", \"text\": \"ok\"}}\\n')"],
                    self.bridge._output_path(turn_id), False, mock.MagicMock(), "",
                )
        self.assertIsInstance(observed["turn"]["codex_pid"], int)
        self.assertGreater(observed["turn"]["codex_pid"], 0)
        finished = self.bridge._read_state()["last_turn"][REAL_THREAD]
        self.assertEqual(finished["status"], "idle")
        self.assertNotIn("codex_pid", finished)
        self.assertNotIn("codex_create_time", finished)

    def test_origin_lock_blocks_reclaim_in_send_delete_set_model_and_wait(self) -> None:
        self.seed_db([
            thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Origin holder"),
            thread_row(id=OTHER_THREAD, cwd=str(self.workspace), title="Origin holder 2"),
        ])
        # A promoted legacy record with no worker_pid and an origin placeholder.
        origin_id = "codex-pending-origin-placeholder"
        turn_id = "26262626-2626-4262-8262-262626262626"
        for session in (REAL_THREAD, OTHER_THREAD):
            state = self.bridge._read_state()
            state["last_turn"][session] = {
                "turn_id": turn_id, "status": "running",
                "started_at": codex_bridge._now_ms() - 3_600_000, "finished_at": None,
                "last_assistant_message": "", "error": None, "returncode": None,
                "origin_session_id": origin_id,
            }
            self.bridge._write_state(state)
        origin_lock = self._hold_session_lock(origin_id)
        try:
            # send_task must not reclaim; it reports SESSION_BUSY.
            self.assert_code("SESSION_BUSY", self.bridge.send_task, "blocked", REAL_THREAD)
            # delete_session must not reclaim; it reports SESSION_BUSY.
            self.assert_code("SESSION_BUSY", self.bridge.delete_session, REAL_THREAD)
            # set_session_model must not reclaim; it reports SESSION_BUSY.
            self.assert_code("SESSION_BUSY", self.bridge.set_session_model, REAL_THREAD, ALT_MODEL)
            # wait_session must not reclaim while origin lock is held.
            self.assertEqual(self.bridge.wait_session(REAL_THREAD, 0)["status"], "running")
            for session in (REAL_THREAD, OTHER_THREAD):
                turn = self.bridge._read_state()["last_turn"][session]
                self.assertEqual(turn["status"], "running")
                self.assertIsNone(turn["error"])
                self.assertIsNone(turn["finished_at"])
        finally:
            origin_lock.release()
        # Origin lock released: send_task can now reclaim and start a new turn.
        sent = self.start_turn("after origin lock released", REAL_THREAD)
        self.assertEqual(sent["status"], "running")
        self.bridge.wait_session(REAL_THREAD, 10)
        self.assertEqual(self.bridge._read_state()["last_turn"][REAL_THREAD]["status"], "idle")

    def test_wait_session_positive_budget_recomputes_remaining_after_session_lock(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Budget recompute")])
        turn_id = "27272727-2727-4272-8272-272727272727"
        self._write_turn(REAL_THREAD, {
            "turn_id": turn_id, "status": "running", "started_at": codex_bridge._now_ms() - 3_600_000,
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
        })
        seen: dict[str, float] = {}
        real_reclaim = CodexBridge._reclaim_dead_turn
        def spy_reclaim(bridge_self, session_id, **kwargs):
            seen["deadline"] = kwargs.get("deadline")
            seen["lock_timeout"] = kwargs.get("lock_timeout")
            return real_reclaim(bridge_self, session_id, **kwargs)
        with mock.patch.object(CodexBridge, "_reclaim_dead_turn", autospec=True, side_effect=spy_reclaim):
            done = self.bridge.wait_session(REAL_THREAD, 1.5)
        self.assertEqual(done["status"], "idle")
        self.assertIs(done["failed"], True)
        self.assertEqual(done["error"], "ORPHAN_RUNNING_RECOVERED")
        self.assertIsNotNone(seen.get("deadline"))
        self.assertIsNotNone(seen.get("lock_timeout"))
        self.assertLessEqual(seen["lock_timeout"], 1.5)
        self.assertGreater(seen["lock_timeout"], 0.0)

    # ----- R2 fourth rework: five precise closure counterfactuals ------------
    def test_running_branch_first_claim_sets_worker_claimed_then_duplicate(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Running claim")])
        turn_id = "31313131-3131-4313-8313-313131313131"
        self._write_turn(REAL_THREAD, {
            "turn_id": turn_id, "status": "running", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
            "worker_pid": os.getpid(), "worker_create_time": 11,
        })
        self.assertIsNone(self.bridge._read_state()["last_turn"][REAL_THREAD].get("worker_claimed"))
        self.assertEqual(self.bridge._claim_worker_turn(REAL_THREAD, turn_id), "claimed")
        claimed = self.bridge._read_state()["last_turn"][REAL_THREAD]
        self.assertIs(claimed["worker_claimed"], True)
        self.assertEqual(self.bridge._claim_worker_turn(REAL_THREAD, turn_id), "duplicate")

    def test_reclaim_state_lock_budget_measured_after_session_locks_acquired(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Budget order")])
        self._write_turn(REAL_THREAD, {
            "turn_id": "32323232-3232-4322-8322-323232323232", "status": "running",
            "started_at": codex_bridge._now_ms(), "finished_at": None, "last_assistant_message": "",
            "error": None, "returncode": None, "worker_pid": os.getpid(), "worker_create_time": None,
        })
        # Record whether the session lock is already held when the clock is
        # consulted for the state-lock budget.
        lock_state = {"held": False}
        clock_reads: list[bool] = []
        def fake_clock() -> float:
            clock_reads.append(lock_state["held"])
            return 100.5
        bridge = CodexBridge(codex_home=self.home, codex_bin=self.fake_bin, clock=fake_clock)
        real_reservation = CodexBridge._session_reservation
        def spy_reservation(bridge_self, session_id):
            res = real_reservation(bridge_self, session_id)
            real_acquire = res.acquire
            def acquire():
                ok = real_acquire()
                if ok:
                    lock_state["held"] = True
                return ok
            res.acquire = acquire
            return res
        captured: dict[str, float] = {}
        real_exclusive = codex_bridge._exclusive_lock
        @contextlib.contextmanager
        def spy_exclusive(path, key, timeout):
            captured["timeout"] = timeout
            with real_exclusive(path, key, timeout) as entered:
                yield entered
        with mock.patch.object(CodexBridge, "_session_reservation", autospec=True, side_effect=spy_reservation), \
                mock.patch.object(codex_bridge, "_exclusive_lock", side_effect=spy_exclusive), \
                mock.patch.object(codex_bridge, "_is_pid_alive", return_value=True):
            self.assertFalse(bridge._reclaim_dead_turn(REAL_THREAD, deadline=110.0))
        self.assertTrue(clock_reads)
        self.assertTrue(all(clock_reads), "budget clock must only be read after session locks are held")
        self.assertAlmostEqual(captured["timeout"], 9.5, places=3)

    def test_worker_main_rejects_dotdot_and_symlink_aliases_to_trusted_job(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Lexical bypass")])
        turn_id = "33333333-3333-4333-8333-333333333333"
        job_path = self.bridge._job_path(turn_id)
        job_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 2, "turn_id": turn_id, "session_id": REAL_THREAD, "prompt": "trusted"}
        job_path.write_text(json.dumps(payload), encoding="utf-8")
        self._write_turn(REAL_THREAD, {
            "turn_id": turn_id, "status": "running", "started_at": codex_bridge._now_ms(),
            "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
            "worker_pid": 987654, "worker_claimed": True, "worker_create_time": 55,
        })
        env = {"CODEX_HOME": str(self.home), "DSH_BRIDGE_CODEX_HOME": str(self.home)}
        # 1) Lexical `..` path that resolves to the trusted job.
        dotdot = str(self.home / "bridge-turns" / ".." / "bridge-turns" / f"{turn_id}.job.json")
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(CodexBridge, "_run_turn", side_effect=AssertionError("must not execute")):
            self.assertNotEqual(codex_bridge._worker_main(["--run-turn-file", dotdot]), 0)
        self.assertTrue(job_path.is_file())
        # 2) Intermediate symlink directory pointing at bridge-turns.
        link_dir = self.root / "alias-turns"
        try:
            os.symlink(job_path.parent, link_dir, target_is_directory=True)
        except (OSError, NotImplementedError):
            link_dir = None
        if link_dir is not None:
            alias = str(link_dir / f"{turn_id}.job.json")
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(CodexBridge, "_run_turn", side_effect=AssertionError("must not execute")):
                self.assertNotEqual(codex_bridge._worker_main(["--run-turn-file", alias]), 0)
            self.assertTrue(job_path.is_file())
        turn = self.bridge._read_state()["last_turn"][REAL_THREAD]
        self.assertEqual(turn["status"], "running")
        self.assertIsNone(turn["error"])

    def test_codex_pid_record_failure_kills_child_and_settles_failed_without_prompt(self) -> None:
        self.seed_db([thread_row(id=REAL_THREAD, cwd=str(self.workspace), title="Record fail")])
        turn_id = "34343434-3434-4434-8434-343434343434"
        real_popen = subprocess.Popen
        pids: list[int] = []
        def recording_popen(args, **kwargs):
            proc = real_popen(args, **kwargs)
            pids.append(proc.pid)
            return proc
        script = "import sys, time; sys.stdin.read(); time.sleep(30)"
        for mode in ("false", "raise"):
            self._write_turn(REAL_THREAD, {
                "turn_id": turn_id, "status": "running", "started_at": codex_bridge._now_ms(),
                "finished_at": None, "last_assistant_message": "", "error": None, "returncode": None,
                "worker_pid": os.getpid(), "worker_claimed": True, "worker_create_time": None,
            })
            if mode == "false":
                patcher = mock.patch.object(CodexBridge, "_record_codex_pid", return_value=False)
            else:
                patcher = mock.patch.object(CodexBridge, "_record_codex_pid", side_effect=RuntimeError("lock broken"))
            with patcher as record_mock, \
                    mock.patch.object(codex_bridge.subprocess, "Popen", side_effect=recording_popen):
                self.bridge._run_turn(
                    REAL_THREAD, turn_id, "never send", [sys.executable, "-c", script],
                    self.bridge._output_path(turn_id), False, mock.MagicMock(), "",
                )
                record_mock.assert_called_once()
            turn = self.bridge._read_state()["last_turn"][REAL_THREAD]
            self.assertEqual(turn["status"], "failed")
            self.assertEqual(turn["error"], "CODEX_PID_RECORD_FAILED")
            self.assertNotIn("codex_pid", turn)
            # The unregistered child must have been terminated and reaped.
            self.assertEqual(len(pids), 1)
            self.assertFalse(codex_bridge._is_pid_alive(pids[0]))
            pids.clear()


class DaemonClientRegressionTests(unittest.TestCase):
    """Daemon discovery/health summary, version-mismatch restart and dispatch gating."""

    SECRET = "daemon-secret-token-7f3a9c2e"

    def setUp(self) -> None:
        self._tempdir = tempfile.TemporaryDirectory(prefix="codex-bridge-daemon-test-")
        self.addCleanup(self._tempdir.cleanup)
        self.root = Path(self._tempdir.name)
        self.home = self.root / "codex-home"
        self.home.mkdir()
        self.workspace = self.root / "Project Alpha"
        self.workspace.mkdir()
        self.log_path = self.root / "fake-codex.jsonl"
        self.fake_script = self.root / "fake_codex.py"
        self.fake_script.write_text("#!" + sys.executable + "\n" + FAKE_CODEX, encoding="utf-8")
        if os.name == "nt":
            self.fake_bin = self.root / "fake_codex.cmd"
            self.fake_bin.write_text(
                '@echo off\r\n"' + sys.executable + '" "' + str(self.fake_script) + '" %*\r\n', encoding="utf-8",
            )
        else:
            self.fake_bin = self.fake_script
            self.fake_script.chmod(0o755)
        (self.home / "config.toml").write_text(DEFAULT_CONFIG, encoding="utf-8")
        (self.home / "cc-switch-model-catalog.json").write_text(json.dumps(DEFAULT_CATALOG, ensure_ascii=False), encoding="utf-8")
        env = mock.patch.dict(os.environ, {
            "DSH_BRIDGE_CODEX_HOME": str(self.home), "DSH_BRIDGE_CODEX_BIN": str(self.fake_bin),
            "CODEX_HOME": str(self.home), "FAKE_CODEX_LOG": str(self.log_path),
            "FAKE_CODEX_THREAD_ID": REAL_THREAD, "PYTHONIOENCODING": "utf-8", "DSH_BRIDGE_CODEX_DAEMON": "",
        })
        env.start()
        self.addCleanup(env.stop)
        self.bridge = CodexBridge(codex_home=self.home, codex_bin=self.fake_bin)
        self._active_sessions: list[str] = []
        self.addCleanup(self._drain_sessions)

    def read_log(self) -> list[dict[str, object]]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def create_pending(self, *, title: str = "Pending", bind: bool = False, **kwargs) -> dict[str, object]:
        return self.bridge.create_session(
            str(self.workspace), title, model=kwargs.pop("model", SLASH_MODEL),
            reasoning_effort=kwargs.pop("reasoning_effort", "high"), bind=bind, **kwargs,
        )

    def start_turn(self, prompt: str, session_id: str | None = None, **kwargs) -> dict[str, object]:
        result = self.bridge.send_task(prompt, session_id, **kwargs)
        if isinstance(result.get("session_id"), str):
            self._active_sessions.append(result["session_id"])
        return result

    def _drain_sessions(self) -> None:
        for session_id in list(self._active_sessions):
            with contextlib.suppress(CodexBridgeError):
                self.bridge.wait_session(session_id, 15)

    def _discovery(self, **overrides: object) -> Path:
        info = {"host": "127.0.0.1", "port": 18990, "token": self.SECRET}
        info.update(overrides)
        path = self.home / "codex-daemon.json"
        path.write_text(json.dumps(info), encoding="utf-8")
        return path

    def test_status_missing_corrupt_or_non_loopback_is_safely_offline_without_token(self) -> None:
        # Missing discovery file.
        missing = self.bridge.get_daemon_status()
        self.assertIs(missing["running"], False)
        self.assertEqual(missing["expected_version"], codex_daemon.DAEMON_VERSION)
        self.assertNotIn(self.SECRET, json.dumps(missing))
        # Corrupt discovery file.
        path = self.home / "codex-daemon.json"
        path.write_text("{not json", encoding="utf-8")
        corrupt = self.bridge.get_daemon_status()
        self.assertIs(corrupt["running"], False)
        self.assertNotIn(self.SECRET, json.dumps(corrupt))
        # Host not 127.0.0.1 / bad port / non-string token must be rejected without any network call.
        for override in ({"host": "0.0.0.0"}, {"host": "localhost"}, {"host": "192.168.1.5"},
                         {"port": 0}, {"port": 70000}, {"port": True}, {"port": "18990"}, {"token": ""}, {"token": 12345}):
            with self.subTest(override=override):
                self._discovery(**override)
                with mock.patch.object(codex_bridge.CodexBridge, "_daemon_request", side_effect=AssertionError("must not connect")), \
                        mock.patch.object(codex_bridge.http.client, "HTTPConnection", side_effect=AssertionError("must not connect")):
                    status = self.bridge.get_daemon_status()
                self.assertIs(status["running"], False)
                self.assertNotIn(self.SECRET, json.dumps(status))
        # Offline (connection refused) still reports running False and never leaks the token.
        self._discovery()
        with mock.patch.object(codex_bridge.CodexBridge, "_daemon_request", side_effect=ConnectionRefusedError("down")):
            offline = self.bridge.get_daemon_status()
        self.assertIs(offline["running"], False)
        self.assertNotIn(self.SECRET, json.dumps(offline))

    def test_status_online_summarizes_and_redacts_token(self) -> None:
        self._discovery()
        calls: list[tuple[object, ...]] = []
        expected = codex_daemon.DAEMON_VERSION

        def fake_request(port, method, path, **kwargs):
            calls.append((port, method, path, kwargs))
            return 200, {"ok": True, "pid": 4321, "daemon_version": expected, "active_turns": 2,
                         "queued_turns": 1, "token": self.SECRET, "uptime_sec": 9.5}

        with mock.patch.object(codex_bridge.CodexBridge, "_daemon_request", side_effect=fake_request):
            status = self.bridge.get_daemon_status()
        self.assertEqual(calls, [(18990, "GET", "/health", {"timeout": codex_bridge.DAEMON_HEALTH_TIMEOUT_SEC})])
        self.assertLessEqual(codex_bridge.DAEMON_HEALTH_TIMEOUT_SEC, 2.0)
        self.assertEqual(set(status), {"running", "pid", "daemon_version", "expected_version", "version_match", "active_turns", "queued_turns"})
        self.assertEqual((status["running"], status["pid"], status["daemon_version"], status["version_match"], status["active_turns"], status["queued_turns"]),
                         (True, 4321, expected, True, 2, 1))
        self.assertNotIn(self.SECRET, json.dumps(status))

        def old_request(port, method, path, **kwargs):
            return 200, {"ok": True, "pid": 11, "daemon_version": "0.0.1", "active_turns": 0, "queued_turns": 0}

        with mock.patch.object(codex_bridge.CodexBridge, "_daemon_request", side_effect=old_request):
            stale = self.bridge.get_daemon_status()
        self.assertEqual((stale["running"], stale["version_match"], stale["daemon_version"]), (True, False, "0.0.1"))

    def test_ensure_daemon_matching_online_returns_without_shutdown_or_spawn(self) -> None:
        expected = codex_daemon.DAEMON_VERSION
        status = {"running": True, "pid": 1, "daemon_version": expected, "expected_version": expected,
                  "version_match": True, "active_turns": 0, "queued_turns": 0}
        with mock.patch.object(CodexBridge, "get_daemon_status", return_value=status), \
                mock.patch.object(CodexBridge, "_spawn_daemon_process", side_effect=AssertionError("must not spawn")), \
                mock.patch.object(CodexBridge, "_daemon_request", side_effect=AssertionError("must not POST")):
            self.assertEqual(self.bridge.ensure_daemon(), status)

    def test_ensure_daemon_version_mismatch_shuts_down_with_bearer_then_spawns_new_quietly(self) -> None:
        expected = codex_daemon.DAEMON_VERSION
        self._discovery()
        no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        events: list[str] = []
        popen_calls: list[tuple[list[str], dict[str, object]]] = []
        old_alive = {"value": True}
        spawn_count = {"value": 0}

        class FakeProcess:
            pid = 777
            def poll(self):
                return None

        def fake_popen(command, **kwargs):
            events.append("spawn")
            popen_calls.append((list(command), dict(kwargs)))
            spawn_count["value"] += 1
            return FakeProcess()

        def fake_request(port, method, path, **kwargs):
            events.append(f"{method} {path}")
            if method == "GET" and path == "/health":
                if spawn_count["value"] == 0:
                    return 200, {"ok": True, "pid": 123, "daemon_version": "0.4.7", "active_turns": 0, "queued_turns": 0}
                return 200, {"ok": True, "pid": 777, "daemon_version": expected, "active_turns": 0, "queued_turns": 0}
            if method == "POST" and path == "/shutdown":
                self.assertEqual(kwargs.get("token"), self.SECRET)
                old_alive["value"] = False
                (self.home / "codex-daemon.json").unlink(missing_ok=True)
                return 200, {"ok": True, "status": "shutting_down", "reason": "SHUTDOWN"}
            raise AssertionError(f"unexpected request {method} {path}")

        def fake_status():
            if spawn_count["value"] == 0 and old_alive["value"]:
                return {"running": True, "pid": 123, "daemon_version": "0.4.7", "expected_version": expected,
                        "version_match": False, "active_turns": 0, "queued_turns": 0}
            if spawn_count["value"] == 0:
                return {"running": False, "pid": None, "daemon_version": None, "expected_version": expected,
                        "version_match": False, "active_turns": 0, "queued_turns": 0}
            return {"running": True, "pid": 777, "daemon_version": expected, "expected_version": expected,
                    "version_match": True, "active_turns": 0, "queued_turns": 0}

        now = {"value": 0.0}

        def clock() -> float:
            now["value"] += 0.01
            return now["value"]

        fake_bridge = CodexBridge(codex_home=self.home, codex_bin=self.fake_bin, clock=clock, sleep=mock.Mock())
        with mock.patch.object(codex_bridge.CodexBridge, "_daemon_request", side_effect=fake_request), \
                mock.patch.object(codex_bridge.CodexBridge, "get_daemon_status", side_effect=fake_status), \
                mock.patch.object(codex_bridge, "_is_pid_alive", side_effect=lambda pid: pid == 123 and old_alive["value"]), \
                mock.patch.object(codex_bridge.os, "name", "nt"), \
                mock.patch.object(codex_bridge.subprocess, "Popen", side_effect=fake_popen), \
                mock.patch.object(codex_bridge, "_retain_detached_worker"):
            result = fake_bridge.ensure_daemon(timeout_sec=5.0)
        self.assertEqual(events, ["POST /shutdown", "spawn"], "old daemon must be shut down before the new one spawns")
        self.assertEqual((result["running"], result["version_match"], result["pid"]), (True, True, 777))
        self.assertEqual(len(popen_calls), 1)
        command, kwargs = popen_calls[0]
        self.assertEqual(command[0], sys.executable)
        self.assertTrue(command[1].replace("\\", "/").endswith("server/codex_daemon.py"), command)
        self.assertEqual(command[2:], ["--codex-home", str(self.home)])
        flags = kwargs["creationflags"]
        self.assertTrue(flags & no_window)
        self.assertTrue(flags & new_group)
        self.assertFalse(flags & detached)
        for stream in ("stdin", "stdout", "stderr"):
            self.assertIs(kwargs[stream], subprocess.DEVNULL)
        self.assertIs(kwargs["close_fds"], True)

    def test_ensure_daemon_breakaway_denied_retries_without_detached_flag(self) -> None:
        no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        calls: list[dict[str, object]] = []

        def fake_popen(command, **kwargs):
            calls.append(dict(kwargs))
            if len(calls) == 1:
                error = OSError(5, "access denied")
                error.winerror = 5  # type: ignore[attr-defined]
                raise error
            return mock.MagicMock(pid=888)

        with mock.patch.object(codex_bridge.os, "name", "nt"), \
                mock.patch.object(codex_bridge.subprocess, "Popen", side_effect=fake_popen), \
                mock.patch.object(codex_bridge, "_retain_detached_worker"):
            self.bridge._spawn_daemon_process()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["creationflags"], no_window | new_group | breakaway)
        self.assertEqual(calls[1]["creationflags"], no_window | new_group)
        for call in calls:
            self.assertTrue(call["creationflags"] & no_window)
            self.assertFalse(call["creationflags"] & detached)
        source = (SERVER_DIR / "codex_bridge.py").read_text(encoding="utf-8")
        self.assertNotIn("DETACHED_PROCESS", source)

    def test_ensure_daemon_shutdown_timeout_raises_structured_error(self) -> None:
        self._discovery()
        stale = {"running": True, "pid": 1, "daemon_version": "0.0.0", "expected_version": "9.9.9",
                 "version_match": False, "active_turns": 0, "queued_turns": 0}
        now = {"value": 0.0}

        def clock() -> float:
            now["value"] += 0.01
            return now["value"]

        fake_bridge = CodexBridge(codex_home=self.home, codex_bin=self.fake_bin, clock=clock, sleep=mock.Mock())
        with mock.patch.object(CodexBridge, "get_daemon_status", return_value=stale), \
                mock.patch.object(CodexBridge, "_daemon_request", return_value=(200, {"ok": True})), \
                mock.patch.object(codex_bridge, "_is_pid_alive", return_value=True), \
                mock.patch.object(CodexBridge, "_spawn_daemon_process", side_effect=AssertionError("must not spawn while old daemon alive")):
            with self.assertRaises(CodexBridgeError) as ctx:
                fake_bridge.ensure_daemon(timeout_sec=1.0)
        self.assertEqual(ctx.exception.code, "DAEMON_SHUTDOWN_TIMEOUT")

    def test_ensure_daemon_waits_for_old_pid_exit_before_spawning_even_when_health_offline(self) -> None:
        """P1-2 reverse case: /health offline but old_pid still alive must block spawn until pid exits."""
        expected = codex_daemon.DAEMON_VERSION
        self._discovery()
        events: list[str] = []
        alive_results = [True, True, False]
        spawns: list[list[str]] = []

        def fake_spawn():
            events.append("spawn")
            spawns.append(["spawned"])
            return mock.MagicMock(pid=999)

        def fake_pid_alive(pid):
            result = alive_results.pop(0) if alive_results else False
            events.append(f"pid:{result}")
            return result

        def fake_request(port, method, path, **kwargs):
            if method == "POST" and path == "/shutdown":
                self.assertEqual(kwargs.get("token"), self.SECRET)
                (self.home / "codex-daemon.json").unlink(missing_ok=True)
                return 200, {"ok": True, "status": "shutting_down", "reason": "SHUTDOWN"}
            raise AssertionError(f"unexpected request {method} {path}")

        status_calls = {"n": 0}

        def fake_status():
            status_calls["n"] += 1
            if status_calls["n"] == 1:
                return {"running": True, "pid": 4321, "daemon_version": "0.4.7", "expected_version": expected,
                        "version_match": False, "active_turns": 0, "queued_turns": 0}
            # /health is offline immediately after shutdown, while old_pid may still be alive.
            if not spawns:
                return {"running": False, "pid": None, "daemon_version": None, "expected_version": expected,
                        "version_match": False, "active_turns": 0, "queued_turns": 0}
            return {"running": True, "pid": 999, "daemon_version": expected, "expected_version": expected,
                    "version_match": True, "active_turns": 0, "queued_turns": 0}

        now = {"value": 0.0}

        def clock() -> float:
            now["value"] += 0.01
            return now["value"]

        fake_bridge = CodexBridge(codex_home=self.home, codex_bin=self.fake_bin, clock=clock, sleep=mock.Mock())
        with mock.patch.object(codex_bridge, "_is_pid_alive", side_effect=fake_pid_alive), \
                mock.patch.object(CodexBridge, "_daemon_request", side_effect=fake_request), \
                mock.patch.object(CodexBridge, "get_daemon_status", side_effect=fake_status), \
                mock.patch.object(CodexBridge, "_spawn_daemon_process", side_effect=fake_spawn):
            result = fake_bridge.ensure_daemon(timeout_sec=5.0)
        self.assertEqual(events, ["pid:True", "pid:True", "pid:False", "spawn"])
        self.assertEqual(len(spawns), 1)
        self.assertEqual((result["running"], result["version_match"], result["pid"]), (True, True, 999))

    def test_send_task_daemon_running_busy_check_and_wait_session_tracks_daemon(self) -> None:
        """P1-1: accepted turn is recorded as running, blocks concurrent send, and wait_session tracks it."""
        self.create_pending(title="Daemon tracked", bind=True)
        self._discovery(port=18992)
        expected = codex_daemon.DAEMON_VERSION
        ready = {"running": True, "pid": 5, "daemon_version": expected, "expected_version": expected,
                 "version_match": True, "active_turns": 0, "queued_turns": 0}
        daemon_state = {"status": "running"}
        requests: list[tuple[str, str]] = []

        def fake_request(port, method, path, **kwargs):
            requests.append((method, path))
            if method == "POST" and path == "/turns":
                return 202, {"ok": True, "turn_id": kwargs["body"]["turn_id"], "status": "queued"}
            if method == "GET" and path.startswith("/turns/"):
                return 200, {"ok": True, "turn_id": path.rsplit("/", 1)[1], "status": daemon_state["status"],
                             "last_assistant_message": "daemon final answer" if daemon_state["status"] == "completed" else ""}
            raise AssertionError(f"unexpected {method} {path}")

        with mock.patch.dict(os.environ, {"DSH_BRIDGE_CODEX_DAEMON": "1"}), \
                mock.patch.object(CodexBridge, "ensure_daemon", return_value=ready), \
                mock.patch.object(CodexBridge, "_daemon_request", side_effect=fake_request):
            sent = self.bridge.send_task("daemon prompt", wait=False)
            self.assertEqual(sent["status"], "running")
            turn = self.bridge._read_state()["last_turn"][sent["session_id"]]
            self.assertEqual(turn["status"], "running")
            self.assertIs(turn["via_daemon"], True)
            self.assertEqual(turn["turn_id"], sent["turn_id"])
            self.assertEqual(turn["daemon_pid"], 5)
            self.assertEqual(turn["model"], SLASH_MODEL)
            self.assertEqual(turn["sandbox_mode"], "read-only")
            self.assertIsInstance(turn["started_at"], int)
            # Immediately concurrent dispatch must be rejected as busy while daemon reports running.
            with self.assertRaises(CodexBridgeError) as busy:
                self.bridge.send_task("concurrent prompt", wait=False)
            self.assertEqual(busy.exception.code, "SESSION_BUSY")
            # wait_session(0) sees the daemon turn running, not idle/completed.
            snapshot = self.bridge.wait_session(sent["session_id"], 0)
            self.assertEqual((snapshot["status"], snapshot["timed_out"], snapshot["completed"]), ("running", True, False))
            # Flip daemon to completed; wait_session must poll until terminal and then return idle.
            daemon_state["status"] = "completed"
            final = self.bridge.wait_session(sent["session_id"], 5)
        self.assertEqual((final["status"], final["completed"], final["timed_out"]), ("idle", True, False))
        self.assertEqual(final["last_assistant_message"], "daemon final answer")
        final_turn = self.bridge._read_state()["last_turn"][sent["session_id"]]
        self.assertEqual(final_turn["status"], "idle")
        self.assertIsNotNone(final_turn["finished_at"])
        self.assertIsNone(final_turn["error"])
        self.assertEqual([m for m, _ in requests].count("POST"), 1, "busy rejection and wait must never re-POST /turns")
        self.assertEqual(self.read_log(), [], "daemon path must never spawn the local worker")

    def test_daemon_turn_offline_settles_failed_with_daemon_offline(self) -> None:
        """wait_session on a via_daemon running turn whose daemon is gone must fail, not misreport idle."""
        self.create_pending(title="Daemon offline", bind=True)
        self._discovery(port=18993)
        expected = codex_daemon.DAEMON_VERSION
        ready = {"running": True, "pid": 5, "daemon_version": expected, "expected_version": expected,
                 "version_match": True, "active_turns": 0, "queued_turns": 0}

        def fake_request(port, method, path, **kwargs):
            if method == "POST" and path == "/turns":
                return 202, {"ok": True, "turn_id": kwargs["body"]["turn_id"], "status": "queued"}
            raise ConnectionRefusedError("daemon gone")

        with mock.patch.dict(os.environ, {"DSH_BRIDGE_CODEX_DAEMON": "1"}), \
                mock.patch.object(CodexBridge, "ensure_daemon", return_value=ready), \
                mock.patch.object(CodexBridge, "_daemon_request", side_effect=fake_request):
            sent = self.bridge.send_task("daemon prompt", wait=False)
        result = self.bridge.wait_session(sent["session_id"], 2)
        self.assertEqual((result["status"], result["failed"], result["error"]), ("idle", True, "DAEMON_OFFLINE"))
        settled = self.bridge._read_state()["last_turn"][sent["session_id"]]
        self.assertEqual((settled["status"], settled["error"]), ("failed", "DAEMON_OFFLINE"))
        # Once settled failed, a new dispatch is allowed again (slot released).
        with mock.patch.dict(os.environ, {"DSH_BRIDGE_CODEX_DAEMON": "1"}), \
                mock.patch.object(CodexBridge, "ensure_daemon", return_value=ready), \
                mock.patch.object(CodexBridge, "_daemon_request", side_effect=fake_request):
            second = self.bridge.send_task("retry prompt", wait=False)
        self.assertNotEqual(second["turn_id"], sent["turn_id"])

    def test_send_task_without_daemon_env_keeps_local_worker_path(self) -> None:
        self.create_pending(title="Local", bind=True)
        with mock.patch.object(CodexBridge, "ensure_daemon", side_effect=AssertionError("daemon must not be used by default")):
            sent = self.start_turn("local prompt")
            done = self.bridge.wait_session(sent["session_id"], 10)
        self.assertEqual(done["status"], "idle")
        self.assertIs(done["completed"], True)
        self.assertEqual([entry["kind"] for entry in self.read_log() if entry["kind"] != "version"], ["exec"])

    def test_send_task_with_daemon_env_posts_turn_and_polls_to_completion(self) -> None:
        self.create_pending(title="Daemon", bind=True)
        self._discovery(port=18991)
        expected = codex_daemon.DAEMON_VERSION
        ready = {"running": True, "pid": 5, "daemon_version": expected, "expected_version": expected,
                 "version_match": True, "active_turns": 0, "queued_turns": 0}
        requests: list[tuple[str, str, dict[str, object]]] = []
        state = {"status": "queued"}

        def fake_request(port, method, path, **kwargs):
            requests.append((method, path, dict(kwargs)))
            if method == "POST" and path == "/turns":
                state["status"] = "completed"
                return 202, {"ok": True, "turn_id": kwargs["body"]["turn_id"], "status": "queued"}
            if method == "GET" and path.startswith("/turns/"):
                return 200, {"ok": True, "turn_id": path.rsplit("/", 1)[1], "status": state["status"]}
            raise AssertionError(f"unexpected {method} {path}")

        with mock.patch.dict(os.environ, {"DSH_BRIDGE_CODEX_DAEMON": "1"}), \
                mock.patch.object(CodexBridge, "ensure_daemon", return_value=ready), \
                mock.patch.object(CodexBridge, "_daemon_request", side_effect=fake_request):
            sent = self.bridge.send_task("daemon prompt", wait=True, timeout_sec=10)
        self.assertEqual(len(requests), 2)
        method, path, kwargs = requests[0]
        self.assertEqual((method, path), ("POST", "/turns"))
        self.assertEqual(kwargs["token"], self.SECRET)
        body = kwargs["body"]
        self.assertEqual(body["prompt"], "daemon prompt")
        self.assertEqual(body["session_id"], sent["session_id"])
        self.assertEqual(body["model"], SLASH_MODEL)
        self.assertEqual(body["sandbox_mode"], "read-only")
        self.assertEqual((sent["status"], sent["completed"], sent["timed_out"]), ("idle", True, False))
        self.assertEqual(self.read_log(), [], "daemon path must not spawn the local worker or codex CLI")

    def test_send_task_daemon_failure_before_acceptance_falls_back_to_local_worker(self) -> None:
        self.create_pending(title="Fallback", bind=True)
        with mock.patch.dict(os.environ, {"DSH_BRIDGE_CODEX_DAEMON": "1"}), \
                mock.patch.object(CodexBridge, "ensure_daemon", side_effect=CodexBridgeError("DAEMON_START_FAILED", "nope")):
            sent = self.start_turn("fallback prompt")
            done = self.bridge.wait_session(sent["session_id"], 10)
        self.assertEqual((done["status"], done["completed"]), ("idle", True))
        self.assertEqual([entry["kind"] for entry in self.read_log() if entry["kind"] != "version"], ["exec"])

    def test_module_level_daemon_helpers_delegate(self) -> None:
        with mock.patch.object(CodexBridge, "get_daemon_status", autospec=True, return_value={"running": False}) as status:
            self.assertEqual(codex_bridge.get_daemon_status(), {"running": False})
            status.assert_called_once()
        with mock.patch.object(CodexBridge, "ensure_daemon", autospec=True, return_value={"running": True}) as ensure:
            self.assertEqual(codex_bridge.ensure_daemon(3.0), {"running": True})
            ensure.assert_called_once()


class CodexCleanupTests(unittest.TestCase):
    """Soft archive / cleanup tests for bridge-managed Codex sessions."""

    def setUp(self) -> None:
        self._tempdir = tempfile.TemporaryDirectory(prefix="codex-cleanup-test-")
        self.addCleanup(self._tempdir.cleanup)
        self.root = Path(self._tempdir.name)
        self.home = self.root / "codex-home"
        self.home.mkdir()
        self.bridge = CodexBridge(codex_home=self.home)

    def write_state(self, state: dict[str, object]) -> Path:
        path = self.home / codex_bridge.STATE_FILE_NAME
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return path

    def pending_state(self, sessions: dict[str, dict[str, object]], **extra: object) -> dict[str, object]:
        state: dict[str, object] = {
            "version": 1,
            "default_workspace": None,
            "default_session_id": None,
            "pending_sessions": sessions,
            "session_models": {},
            "last_turn": {},
            "aliases": {},
            "deleted_sessions": {},
        }
        state.update(extra)
        return state

    @staticmethod
    def pending_meta(
        session_id: str,
        workspace: str,
        updated_at: int,
        *,
        created_at: int | None = None,
        title: str | None = None,
    ) -> dict[str, object]:
        return {
            "session_id": session_id,
            "title": title or session_id,
            "workspace": workspace,
            "model": ALT_MODEL,
            "provider": "openai",
            "reasoning_effort": "low",
            "sandbox_mode": "read-only",
            "created_at": created_at if created_at is not None else updated_at,
            "updated_at": updated_at,
        }

    def test_defaults_are_dry_run_keep_3_soft_archive_and_legacy_state_reads_unarchived(self) -> None:
        old = 1_000_000
        state = self.pending_state(
            {
                f"codex-pending-{index}": self.pending_meta(f"codex-pending-{index}", "C:/work/a", old + index)
                for index in range(5)
            }
        )
        path = self.write_state(state)
        before = path.read_bytes()
        result = self.bridge.cleanup_sessions()
        self.assertEqual(
            set(result),
            {"ok", "dry_run", "keep_per_workspace", "hard_delete", "candidates", "archived_ids", "deleted_ids", "skipped"},
        )
        self.assertEqual(result["ok"], True)
        self.assertIs(result["dry_run"], True)
        self.assertEqual(result["keep_per_workspace"], 3)
        self.assertIs(result["hard_delete"], False)
        self.assertEqual([c["session_id"] for c in result["candidates"]], ["codex-pending-0", "codex-pending-1"])
        self.assertEqual(result["archived_ids"], [])
        self.assertEqual(result["deleted_ids"], [])
        self.assertEqual(path.read_bytes(), before)
        # Legacy records without archived/archived_at are visible and not archived.
        sessions = self.bridge.list_sessions(include_archived=True)
        self.assertTrue(all(session["archived"] is False for session in sessions))
        self.assertEqual(len(self.bridge.list_sessions()), 5)

    def test_soft_archive_then_unarchive_round_trip(self) -> None:
        old = 1_000_000
        state = self.pending_state(
            {
                f"codex-pending-{index}": self.pending_meta(f"codex-pending-{index}", "C:\\work\\A", old + index)
                for index in range(5)
            }
        )
        path = self.write_state(state)
        result = self.bridge.cleanup_sessions(dry_run=False)
        self.assertIs(result["dry_run"], False)
        self.assertIs(result["hard_delete"], False)
        self.assertEqual([c["session_id"] for c in result["candidates"]], ["codex-pending-0", "codex-pending-1"])
        self.assertEqual(result["archived_ids"], ["codex-pending-0", "codex-pending-1"])
        self.assertEqual(result["deleted_ids"], [])

        visible = self.bridge.list_sessions()
        self.assertEqual([s["id"] for s in visible], ["codex-pending-4", "codex-pending-3", "codex-pending-2"])
        all_sessions = self.bridge.list_sessions(include_archived=True)
        self.assertEqual(len(all_sessions), 5)
        flags = {s["id"]: s["archived"] for s in all_sessions}
        self.assertEqual(flags, {
            "codex-pending-0": True,
            "codex-pending-1": True,
            "codex-pending-2": False,
            "codex-pending-3": False,
            "codex-pending-4": False,
        })
        stored = json.loads(path.read_text(encoding="utf-8"))
        for archived_id in ("codex-pending-0", "codex-pending-1"):
            self.assertIs(stored["archived_sessions"][archived_id]["archived"], True)
            self.assertIsInstance(stored["pending_sessions"][archived_id]["archived_at"], int)

        # Archived sessions are excluded from active retention: 3 active sessions are all kept.
        second = self.bridge.cleanup_sessions(dry_run=True)
        self.assertEqual(second["candidates"], [])
        # Restore one and it becomes visible again.
        removed = self.bridge.unarchive_session("codex-pending-0")
        self.assertEqual(removed["ok"], True)
        self.assertIs(removed["archived"], False)
        ids = [s["id"] for s in self.bridge.list_sessions()]
        self.assertIn("codex-pending-0", ids)
        self.assertNotIn("codex-pending-1", ids)
        # Idempotent unarchive (repeat and unknown id) is a no-op without rewriting the file.
        unchanged = path.read_bytes()
        self.assertIs(self.bridge.unarchive_session("codex-pending-0")["unarchived"], False)
        self.assertEqual(path.read_bytes(), unchanged)
        self.bridge.unarchive_session("never-seen")

        # Token/secret material never appears in results or stored state.
        self.assertNotIn("token", path.read_text(encoding="utf-8").lower())
        for secret in ("config-secret-key", "catalog-secret-key", "CONFIG_SECRET_ENV"):
            self.assertNotIn(secret, json.dumps(result))
            self.assertNotIn(secret, path.read_text(encoding="utf-8"))

    def test_protection_invariants_for_running_bound_and_fresh_sessions(self) -> None:
        now = codex_bridge._now_ms()
        old = now - 10 * 86_400_000
        sessions = {
            "running": self.pending_meta("running", "C:/work/a", old),
            "bound": self.pending_meta("bound", "C:/work/a", old + 1),
            "fresh": self.pending_meta("fresh", "C:/work/a", now - 10_000),
            "stale-a": self.pending_meta("stale-a", "C:/work/a", old + 2),
            "newest": self.pending_meta("newest", "C:/work/a", old + 3),
        }
        state = self.pending_state(
            sessions,
            default_workspace="C:/work/a",
            default_session_id="bound",
            last_turn={
                "running": {
                    "turn_id": "t",
                    "status": "running",
                    "started_at": old,
                    "finished_at": None,
                    "via_daemon": True,
                }
            },
        )
        path = self.write_state(state)
        before = path.read_bytes()
        preview = self.bridge.cleanup_sessions(dry_run=True, keep_per_workspace=0, min_age_sec=60)
        self.assertEqual([c["session_id"] for c in preview["candidates"]], ["stale-a", "newest"])
        reasons = {item["session_id"]: item["reason"] for item in preview["skipped"]}
        self.assertEqual(reasons, {
            "running": "busy",
            "bound": "bound",
            "fresh": "protected_new_session",
        })
        self.assertEqual(path.read_bytes(), before)

        # Real soft archive skips them all; only the stale unbound idle candidate is archived.
        soft = self.bridge.cleanup_sessions(dry_run=False, keep_per_workspace=0, min_age_sec=60)
        self.assertEqual(soft["archived_ids"], ["stale-a", "newest"])
        self.assertEqual(soft["deleted_ids"], [])
        stored = self.bridge._read_state()
        self.assertEqual(set(stored["archived_sessions"]), {"stale-a", "newest"})
        for protected in ("running", "bound", "fresh"):
            self.assertIn(protected, self.bridge._read_state()["pending_sessions"])
            self.assertNotIn(protected, stored["archived_sessions"])

        # Hard delete obeys the same protections; already archived candidates are skipped.
        hard = self.bridge.cleanup_sessions(dry_run=False, hard_delete=True, keep_per_workspace=0, min_age_sec=60)
        self.assertEqual(hard["archived_ids"], [])
        self.assertEqual(hard["deleted_ids"], [])
        for archived_id in ("stale-a", "newest"):
            self.assertNotIn(archived_id, hard["deleted_ids"])
        self.assertIn("running", [s["id"] for s in self.bridge.list_sessions()])
        self.assertIn("bound", [s["id"] for s in self.bridge.list_sessions()])
        self.assertIn("fresh", [s["id"] for s in self.bridge.list_sessions()])

        # With keep_per_workspace=1 the fresh session is the retained slot; a newer
        # but still protected session beyond keep is skipped, never archived.
        later = now - 120_000
        sessions2 = {
            "p1": self.pending_meta("p1", "C:/work/p", later),
            "p2": self.pending_meta("p2", "C:/work/p", later - 1),
            "r1": self.pending_meta("r1", "C:/work/p", now - 10_000),
            "r2": self.pending_meta("r2", "C:/work/p", now - 20_000),
            "r3": self.pending_meta("r3", "C:/work/p", now - 30_000),
        }
        self.write_state(self.pending_state(sessions2))
        retention = self.bridge.cleanup_sessions(dry_run=True, keep_per_workspace=2, min_age_sec=60)
        self.assertEqual([c["session_id"] for c in retention["candidates"]], ["p2", "p1"])
        self.assertEqual(
            retention["skipped"],
            [{"session_id": "r3", "reason": "protected_new_session"}],
        )

    def test_running_worker_detected_for_landed_thread_rows(self) -> None:
        now = codex_bridge._now_ms()
        old = now - 30 * 86_400_000
        state = self.pending_state({})
        state["last_turn"] = {
            "r1": {
                "turn_id": "t",
                "status": "running",
                "started_at": old,
                "finished_at": None,
                "via_daemon": True,
            }
        }
        state["managed_session_ids"] = ["r1"]
        self.write_state(state)
        # No DB row: pending metadata is required; use a fake row via a patched reader.
        rows = [{"id": "r1", "cwd": "C:/work/a", "title": "R", "archived": 0, "updated_at_ms": old}]
        with mock.patch.object(self.bridge, "_read_thread_rows", return_value=rows):
            result = self.bridge.cleanup_sessions(dry_run=False, keep_per_workspace=0)
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["archived_ids"], [])
        self.assertEqual(result["skipped"], [{"session_id": "r1", "reason": "busy"}])

    def test_workspace_isolation_and_filter(self) -> None:
        old = 1_000_000
        sessions = {}
        for workspace, prefix in (("C:/work/a", "a"), ("C:/work/b", "b")):
            for index in range(4):
                sid = f"{prefix}-{index}"
                sessions[sid] = self.pending_meta(sid, workspace, old + index)
        self.write_state(self.pending_state(sessions))
        result = self.bridge.cleanup_sessions(dry_run=False, keep_per_workspace=3)
        self.assertEqual(result["archived_ids"], ["a-0", "b-0"])
        visible = [s["id"] for s in self.bridge.list_sessions()]
        self.assertEqual(sorted(visible), ["a-1", "a-2", "a-3", "b-1", "b-2", "b-3"])

        # Workspace filter only touches the selected workspace and normalized variants match.
        self.write_state(self.pending_state(sessions))
        filtered = self.bridge.cleanup_sessions(workspace="c:\\WORK\\B\\", dry_run=False, keep_per_workspace=3)
        self.assertEqual(filtered["archived_ids"], ["b-0"])
        self.assertEqual([s["id"] for s in self.bridge.list_sessions(workspace="C:/work/a")], ["a-3", "a-2", "a-1", "a-0"])
        self.assertEqual([s["id"] for s in self.bridge.list_sessions(workspace="C:/work/b")], ["b-3", "b-2", "b-1"])

    def test_hard_delete_removes_only_records_and_preserves_protected(self) -> None:
        now = codex_bridge._now_ms()
        old = now - 10 * 86_400_000
        sessions = {
            "old-1": self.pending_meta("old-1", "C:/work/a", old),
            "old-2": self.pending_meta("old-2", "C:/work/a", old + 1),
            "new-1": self.pending_meta("new-1", "C:/work/a", old + 2),
            "new-2": self.pending_meta("new-2", "C:/work/a", old + 3),
            "new-3": self.pending_meta("new-3", "C:/work/a", old + 4),
        }
        path = self.write_state(self.pending_state(sessions, managed_session_ids=["old-1", "old-2"]))
        result = self.bridge.cleanup_sessions(dry_run=False, hard_delete=True, keep_per_workspace=3, min_age_sec=60)
        self.assertEqual(result["archived_ids"], [])
        self.assertEqual(result["deleted_ids"], ["old-1", "old-2"])
        self.assertIs(result["hard_delete"], True)
        remaining = self.bridge._read_state()
        for gone in ("old-1", "old-2"):
            self.assertNotIn(gone, remaining["pending_sessions"])
            self.assertNotIn(gone, remaining["managed_session_ids"])
            self.assertIn(gone, remaining["deleted_sessions"])
        self.assertEqual([s["id"] for s in self.bridge.list_sessions()], ["new-3", "new-2", "new-1"])
        self.assertEqual(len(self.bridge.list_sessions(include_archived=True)), 3)
        self.assertTrue(path.exists())

    def test_cleanup_never_touches_unmanaged_sessions(self) -> None:
        now = codex_bridge._now_ms()
        old = now - 10 * 86_400_000
        state = self.pending_state(
            {"managed": self.pending_meta("managed", "C:/work/a", old)},
            managed_session_ids=["managed"],
        )
        self.write_state(state)
        rows = [
            {"id": "external-1", "cwd": "C:/work/a", "title": "Ext", "archived": 0, "updated_at_ms": old},
            {"id": "external-2", "cwd": "C:/work/a", "title": "Ext", "archived": 0, "updated_at_ms": old + 1},
        ]
        with mock.patch.object(self.bridge, "_read_thread_rows", return_value=rows):
            result = self.bridge.cleanup_sessions(dry_run=False, keep_per_workspace=0, min_age_sec=60)
        self.assertEqual(result["archived_ids"], ["managed"])
        self.assertEqual(result["deleted_ids"], [])
        self.assertNotIn("external-1", json.dumps(self.bridge._read_state()["archived_sessions"]))
        self.assertNotIn("external-2", json.dumps(self.bridge._read_state()["archived_sessions"]))

    def test_dry_run_does_not_reclaim_dead_worker_or_remove_job_file(self) -> None:
        now = codex_bridge._now_ms()
        old = now - 10 * 86_400_000
        turn_id = "44444444-4444-4444-8444-444444444444"
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        process.wait(timeout=10)
        job_path = self.home / "bridge-turns" / f"{turn_id}.job.json"
        job_path.parent.mkdir(parents=True, exist_ok=True)
        job_bytes = ('{"turn_id": "' + turn_id + '"}\n').encode("utf-8")
        job_path.write_bytes(job_bytes)
        state = self.pending_state(
            {"orphan": self.pending_meta("orphan", "C:/work/a", old)},
            last_turn={
                "orphan": {
                    "turn_id": turn_id,
                    "status": "running",
                    "started_at": old,
                    "finished_at": None,
                    "via_daemon": False,
                    "worker_pid": process.pid,
                }
            },
        )
        path = self.write_state(state)
        before = path.read_bytes()
        preview = self.bridge.cleanup_sessions(dry_run=True, keep_per_workspace=0, min_age_sec=60)
        self.assertEqual(preview["candidates"], [])
        self.assertEqual(preview["archived_ids"], [])
        self.assertEqual(preview["deleted_ids"], [])
        self.assertEqual(preview["skipped"], [{"session_id": "orphan", "reason": "busy"}])
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(job_path.is_file())
        self.assertEqual(job_path.read_bytes(), job_bytes)
        stored = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(stored["last_turn"]["orphan"]["status"], "running")

    def test_invalid_arguments_are_rejected_without_touching_state(self) -> None:
        path = self.write_state(self.pending_state({}))
        original = path.read_bytes()
        for kwargs in (
            {"keep_per_workspace": -1},
            {"keep_per_workspace": 1001},
            {"keep_per_workspace": 1.5},
            {"keep_per_workspace": True},
            {"keep_per_workspace": "3"},
            {"dry_run": "yes"},
            {"dry_run": 1},
            {"hard_delete": "no"},
            {"hard_delete": None},
            {"min_age_sec": -1},
            {"min_age_sec": True},
            {"workspace": ""},
            {"workspace": "   "},
            {"workspace": 7},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(CodexBridgeError) as caught:
                    self.bridge.cleanup_sessions(**kwargs)
                self.assertEqual(caught.exception.code, "INVALID_REQUEST")
                self.assertEqual(path.read_bytes(), original)
        for bad in ("yes", 1, None):
            with self.subTest(include_archived=bad):
                with self.assertRaises(CodexBridgeError) as caught:
                    self.bridge.list_sessions(include_archived=bad)
                self.assertEqual(caught.exception.code, "INVALID_REQUEST")
        with self.assertRaises(CodexBridgeError) as caught:
            self.bridge.unarchive_session("  ")
        self.assertEqual(caught.exception.code, "INVALID_REQUEST")
        self.assertEqual(path.read_bytes(), original)
        # Empty session list returns empty results without rewriting the file.
        empty = self.bridge.cleanup_sessions(dry_run=False)
        self.assertEqual(empty["candidates"], [])
        self.assertEqual(empty["archived_ids"], [])
        self.assertEqual(empty["deleted_ids"], [])
        self.assertEqual(path.read_bytes(), original)


class CodexProviderPolicyTests(unittest.TestCase):
    """Persistent provider policy and explicit quota-exhaustion fallback."""

    SESSION_ID = REAL_THREAD

    def setUp(self) -> None:
        self._tempdir = tempfile.TemporaryDirectory(prefix="codex-policy-test-")
        self.addCleanup(self._tempdir.cleanup)
        self.root = Path(self._tempdir.name)
        self.home = self.root / "codex-home"
        self.home.mkdir()
        self.workspace = self.root / "ws"
        self.workspace.mkdir()
        self.bridge = CodexBridge(codex_home=self.home, codex_bin=self.root / "fake-codex.cmd")

    def write_state(self, state: dict[str, object]) -> Path:
        path = self.home / codex_bridge.STATE_FILE_NAME
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return path

    def pending_state(self, sessions: dict[str, dict[str, object]], **extra: object) -> dict[str, object]:
        state: dict[str, object] = {
            "version": 1, "default_workspace": None, "default_session_id": None,
            "pending_sessions": sessions, "session_models": {}, "last_turn": {},
            "aliases": {}, "deleted_sessions": {},
        }
        state.update(extra)
        return state

    @staticmethod
    def pending_meta(session_id: str, workspace: str, updated_at: int) -> dict[str, object]:
        return {
            "session_id": session_id, "title": session_id, "workspace": workspace,
            "model": SLASH_MODEL, "provider": "codex", "reasoning_effort": "high",
            "sandbox_mode": "read-only", "created_at": updated_at, "updated_at": updated_at,
        }

    def write_catalog(self) -> None:
        (self.home / "config.toml").write_text(
            'model = "' + SLASH_MODEL + '"\nmodel_provider = "codex"\nmodel_catalog_json = "policy-catalog.json"\n',
            encoding="utf-8",
        )
        (self.home / "policy-catalog.json").write_text(json.dumps({"models": [
            {"slug": SLASH_MODEL, "provider": "codex", "supported_reasoning_levels": [{"effort": "high"}]},
            {"slug": SLASH_MODEL, "provider": "backup", "supported_reasoning_levels": [{"effort": "high"}]},
            {"slug": ALT_MODEL, "provider": "other", "supported_reasoning_levels": [{"effort": "high"}]},
        ]}), encoding="utf-8")

    def test_default_policy_and_legacy_state_read_without_rewriting_file(self) -> None:
        path = self.write_state(self.pending_state({}))
        before = path.read_bytes()
        self.assertEqual(
            self.bridge.get_provider_policy(),
            {"ok": True, "primary_provider": "codex", "fallback_provider": None},
        )
        self.assertEqual(path.read_bytes(), before)

    def test_policy_persists_preserves_state_and_rejects_invalid_without_writing(self) -> None:
        self.write_catalog()
        sessions = {f"codex-pending-{i}": self.pending_meta(f"codex-pending-{i}", "C:/work/a", 1_000_000 + i) for i in range(3)}
        state = self.pending_state(sessions, default_workspace="C:/work/a", default_session_id="codex-pending-0")
        state["archived_sessions"] = {"old": {"archived": True, "archived_at": 123}}
        path = self.write_state(state)

        saved = self.bridge.set_provider_policy("codex", "backup")
        self.assertEqual(saved, {"ok": True, "primary_provider": "codex", "fallback_provider": "backup"})
        stored = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(stored["provider_policy"], {"primary_provider": "codex", "fallback_provider": "backup"})
        self.assertEqual(stored["pending_sessions"], sessions)
        self.assertEqual(stored["default_session_id"], "codex-pending-0")
        self.assertEqual(stored["archived_sessions"], {"old": {"archived": True, "archived_at": 123}})
        self.assertEqual(self.bridge.get_provider_policy()["fallback_provider"], "backup")
        for secret in ("config-secret-key", "catalog-secret-key", "CONFIG_SECRET_ENV", "api_key"):
            self.assertNotIn(secret, path.read_text(encoding="utf-8"))
            self.assertNotIn(secret, json.dumps(saved))

        before_bad = path.read_bytes()
        for kwargs in (
            {"primary_provider": "nope"}, {"primary_provider": ""}, {"primary_provider": "   "},
            {"primary_provider": 7}, {"primary_provider": ["codex"]},
            {"primary_provider": "codex", "fallback_provider": "missing-provider"},
            {"primary_provider": "codex", "fallback_provider": "codex"},
            {"primary_provider": "codex", "fallback_provider": 5},
            {"primary_provider": "codex", "fallback_provider": True},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(CodexBridgeError) as caught:
                    self.bridge.set_provider_policy(**kwargs)
                self.assertEqual(caught.exception.code, "INVALID_REQUEST")
                self.assertEqual(path.read_bytes(), before_bad)
        # Omitting fallback keeps it; null / "" / clear_fallback clears it.
        self.assertEqual(self.bridge.set_provider_policy("codex")["fallback_provider"], "backup")
        self.assertIsNone(self.bridge.set_provider_policy("backup", "")["fallback_provider"])
        self.bridge.set_provider_policy("codex", "backup")
        self.assertIsNone(self.bridge.set_provider_policy("codex", None)["fallback_provider"])
        self.bridge.set_provider_policy("codex", "backup")
        self.assertIsNone(self.bridge.set_provider_policy(fallback_provider="")["fallback_provider"])
        self.bridge.set_provider_policy("codex", "backup")
        self.assertIsNone(self.bridge.set_provider_policy(clear_fallback=True)["fallback_provider"])
        stored = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(stored["provider_policy"], {"primary_provider": "codex", "fallback_provider": None})

    def test_malformed_policy_state_reports_error_without_overwrite(self) -> None:
        for malformed in ("broken", [], None, {}, {"fallback_provider": None}, {"primary_provider": "codex"},
                          {"primary_provider": ""}, {"primary_provider": 5}, {"primary_provider": "codex", "fallback_provider": 9},
                          {"primary_provider": "codex", "fallback_provider": ""}, {"primary_provider": "codex", "fallback_provider": "   "},
                          {"primary_provider": "codex", "fallback_provider": "codex"}):
            with self.subTest(malformed=malformed):
                state = self.pending_state({})
                state["provider_policy"] = malformed
                path = self.write_state(state)
                before = path.read_bytes()
                for call in (self.bridge.get_provider_policy, self.bridge.set_provider_policy):
                    with self.assertRaises(CodexBridgeError) as caught:
                        call()
                    self.assertEqual(caught.exception.code, "STATE_CORRUPT")
                    self.assertEqual(path.read_bytes(), before)

    def test_quota_exhaustion_detection_is_precise(self) -> None:
        for signal in (
            "insufficient_quota", "Quota exceeded", "quota exhausted", "usage limit reached",
            "usage limit exceeded", "usage limit hit", "usage limit exhausted",
            "Rate limit reached for requests", "rate_limit_exceeded", "HTTP 429 Too Many Requests",
            "status code 429", "error 429:", "billing hard limit reached", "Your credit balance is too low",
            "credit balance exhausted", "credit balance is insufficient", "credit balance depleted",
            "insufficient credits", "额度已耗尽", "配额用尽", "429", "429 Too Many Requests", "请求失败 (429)",
        ):
            with self.subTest(signal=signal):
                self.assertIs(codex_bridge._is_quota_exhausted_error(signal), True)
        for text in (
            "", "Syntax error: unexpected token", "invalid JSON", "request timed out",
            "401 Unauthorized", "403 Forbidden", "authentication failed", "invalid_api_key",
            "connection reset by peer", "network is unreachable", "model gpt-5 not found",
            "turn failed", "elapsed 429 ms", "took 429s", "code 429.5", "rate limit", "quota",
            "limit exceeded", "credit balance check failed", "usage limit info", "usage limit remaining: 100",
            "credit balance", "credit balance is fine", "usage limit", "usage limit warning", None, 429,
        ):
            with self.subTest(text=text):
                self.assertIs(codex_bridge._is_quota_exhausted_error(text), False)

    def _make_bridge(self, label: str, *, primary: str, fallback: str | None = None) -> CodexBridge:
        home = self.root / ("home-" + label)
        home.mkdir()
        script = self.root / ("fake-" + label + ".py")
        script.write_text(
            "#!" + sys.executable + "\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "provider = next((p.split('=', 1)[1].strip('\"') for p in args if p.startswith('model_provider=')), 'codex')\n"
            "log = Path(os.environ['QUOTA_LOG'])\n"
            "with log.open('a', encoding='utf-8') as handle:\n"
            "    handle.write(json.dumps({'argv': args, 'provider': provider}) + '\\n')\n"
            "def fail(message):\n"
            "    print(json.dumps({'type': 'turn.failed', 'error': {'message': message}}), flush=True)\n"
            "    sys.exit(1)\n"
            "print(json.dumps({'type': 'thread.started', 'thread_id': '" + REAL_THREAD + "'}), flush=True)\n"
            "if provider == os.environ.get('QUOTA_FAIL_PROVIDER', 'codex'):\n"
            "    fail(" + repr(primary) + ")\n"
            "if " + repr(fallback) + ":\n"
            "    fail(" + repr(fallback) + ")\n"
            "out = args[args.index('-o') + 1] if '-o' in args else ''\n"
            "if out:\n"
            "    Path(out).write_text('backup answer', encoding='utf-8')\n"
            "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'backup answer'}}), flush=True)\n",
            encoding="utf-8",
        )
        if os.name == "nt":
            launcher = self.root / ("fake-" + label + ".cmd")
            launcher.write_text('@echo off\r\n"' + sys.executable + '" "' + str(script) + '" %*\r\n', encoding="utf-8")
        else:
            script.chmod(0o755)
            launcher = script
        (home / "config.toml").write_text(
            'model = "' + SLASH_MODEL + '"\nmodel_provider = "codex"\nmodel_catalog_json = "policy-catalog.json"\n',
            encoding="utf-8",
        )
        (home / "policy-catalog.json").write_text(json.dumps({"models": [
            {"slug": SLASH_MODEL, "provider": "codex", "supported_reasoning_levels": [{"effort": "high"}]},
            {"slug": SLASH_MODEL, "provider": "backup", "supported_reasoning_levels": [{"effort": "high"}]},
            {"slug": ALT_MODEL, "provider": "codex", "supported_reasoning_levels": [{"effort": "high"}]},
            {"slug": ALT_MODEL, "provider": "other", "supported_reasoning_levels": [{"effort": "high"}]},
        ]}), encoding="utf-8")
        return CodexBridge(codex_home=home, codex_bin=launcher)

    def _log(self) -> list[dict[str, object]]:
        path = self.root / "quota-log.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _run(self, bridge: CodexBridge, model: str = SLASH_MODEL, provider: str = "codex") -> dict[str, object]:
        created = bridge.create_session(
            str(self.workspace), "Quota", model=model, provider=provider, reasoning_effort="high", bind=True,
        )
        sent = bridge.send_task("do work", created["session_id"])
        try:
            return bridge.wait_session(sent["session_id"], 15)
        finally:
            with contextlib.suppress(CodexBridgeError):
                bridge.delete_session(sent["session_id"])

    def test_explicit_quota_errors_fall_back_once_and_report_source(self) -> None:
        for label, message in (("insufficient", "insufficient_quota"), ("usage", "usage limit reached"), ("ratelimit", "HTTP 429 Too Many Requests")):
            with self.subTest(message=message):
                log_path = self.root / "quota-log.jsonl"
                if log_path.exists():
                    log_path.unlink()
                with mock.patch.dict(os.environ, {"QUOTA_LOG": str(log_path)}):
                    bridge = self._make_bridge(label, primary=message)
                    self.assertEqual(bridge.set_provider_policy("codex", "backup")["fallback_provider"], "backup")
                    done = self._run(bridge)
                self.assertIs(done["completed"], True, done)
                self.assertEqual(done["last_assistant_message"], "backup answer")
                self.assertEqual(done["model_provider"], "backup")
                self.assertEqual(done["provider_fallback"], {
                    "from_provider": "codex", "to_provider": "backup", "reason": "quota_exhausted",
                })
                self.assertEqual([entry["provider"] for entry in self._log()], ["codex", "backup"])
                turn = bridge._read_state()["last_turn"][done["session_id"]]
                self.assertEqual(turn["provider"], "backup")
                self.assertEqual(turn["provider_fallback"], done["provider_fallback"])

    def test_non_quota_errors_never_fall_back(self) -> None:
        for label, text in (
            ("auth401", "401 Unauthorized: invalid API key"), ("auth403", "403 Forbidden"),
            ("timeout", "request timed out after 30s"), ("syntax", "Syntax error: unexpected token"),
            ("network", "connection reset by peer"), ("model", "model not found"),
            ("credit-check", "credit balance check failed"), ("usage-info", "usage limit info"),
        ):
            with self.subTest(text=text):
                log_path = self.root / "quota-log.jsonl"
                if log_path.exists():
                    log_path.unlink()
                with mock.patch.dict(os.environ, {"QUOTA_LOG": str(log_path)}):
                    bridge = self._make_bridge(label, primary=text)
                    bridge.set_provider_policy("codex", "backup")
                    done = self._run(bridge)
                self.assertIs(done["completed"], False)
                self.assertEqual(done.get("error"), text)
                self.assertNotIn("provider_fallback", done)
                self.assertEqual(done.get("model_provider"), "codex")
                self.assertEqual([entry["provider"] for entry in self._log()], ["codex"])

    def test_no_fallback_when_unconfigured_or_fallback_also_fails(self) -> None:
        for label, fallback, configured in (
            ("unconfigured", None, False), ("fallback-fails", "backup also hit usage limit", True),
        ):
            with self.subTest(label=label):
                log_path = self.root / "quota-log.jsonl"
                if log_path.exists():
                    log_path.unlink()
                with mock.patch.dict(os.environ, {"QUOTA_LOG": str(log_path)}):
                    bridge = self._make_bridge(label, primary="insufficient_quota", fallback=fallback)
                    if configured:
                        bridge.set_provider_policy("codex", "backup")
                    done = self._run(bridge)
                self.assertIs(done["completed"], False)
                self.assertEqual(
                    [entry["provider"] for entry in self._log()], ["codex", "backup"] if configured else ["codex"],
                )
                if configured:
                    self.assertEqual(done["error"], fallback)
                    self.assertEqual(done["model_provider"], "backup")
                    self.assertEqual(done["provider_fallback"]["to_provider"], "backup")
                else:
                    self.assertEqual(done["error"], "insufficient_quota")
                    self.assertNotIn("provider_fallback", done)
                    self.assertEqual(done.get("model_provider"), "codex")

    def test_pinned_other_provider_and_missing_fallback_model_do_not_fall_back(self) -> None:
        for label, model, policy_primary in (
            ("pinned", SLASH_MODEL, "other"), ("no-fallback-model", ALT_MODEL, "codex"),
        ):
            with self.subTest(label=label):
                log_path = self.root / "quota-log.jsonl"
                if log_path.exists():
                    log_path.unlink()
                with mock.patch.dict(os.environ, {"QUOTA_LOG": str(log_path)}):
                    bridge = self._make_bridge(
                        label, primary="insufficient_quota", fallback="unexpected fallback invocation",
                    )
                    state = bridge._read_state()
                    state["provider_policy"] = {"primary_provider": policy_primary, "fallback_provider": "backup"}
                    bridge._write_state(state)
                    created = bridge.create_session(
                        str(self.workspace), "Pinned", model=model, provider="codex",
                        reasoning_effort="high", bind=True,
                    )
                    sent = bridge.send_task("do work", created["session_id"])
                    done = bridge.wait_session(sent["session_id"], 15)
                self.assertIs(done["completed"], False)
                self.assertNotIn("provider_fallback", done)
                log = self._log()
                if label == "pinned":
                    # The session is pinned to 'codex' while the policy primary is 'other'.
                    self.assertEqual([entry["provider"] for entry in log], ["codex"])
                else:
                    # ALT_MODEL is not offered by the fallback provider 'backup'.
                    self.assertEqual([entry["provider"] for entry in log], ["codex"])
                self.assertEqual(done.get("error"), "insufficient_quota")

    def test_primary_provider_locks_model_selection_and_aligns_with_fallback(self) -> None:
        self.write_catalog()
        self.assertEqual(self.bridge.set_provider_policy("backup", "codex")["primary_provider"], "backup")
        # Backup offers SLASH_MODEL too; omitting provider now locks the persisted primary.
        created = self.bridge.create_session(str(self.workspace), "Primary", model=SLASH_MODEL, reasoning_effort="high", bind=False)
        self.assertEqual(created["model_provider"], "backup")
        session_id = created["session_id"]
        self.assertEqual(self.bridge._read_state()["pending_sessions"][session_id]["provider"], "backup")
        # Explicit provider still wins over the persisted primary.
        explicit = self.bridge.create_session(
            str(self.workspace), "Explicit", model=SLASH_MODEL, provider="codex", reasoning_effort="high", bind=False,
        )
        self.assertEqual(explicit["model_provider"], "codex")
        # set_session_model without provider resolves via the persisted primary as well.
        switched = self.bridge.set_session_model(session_id, model=SLASH_MODEL, reasoning_effort="high")
        self.assertEqual(switched["model_provider"], "backup")
        self.assertEqual(self.bridge._read_state()["pending_sessions"][session_id]["provider"], "backup")
        switched_codex = self.bridge.set_session_model(session_id, model=SLASH_MODEL, provider="codex", reasoning_effort="high")
        self.assertEqual(switched_codex["model_provider"], "codex")
        # A model only offered outside the primary keeps the original unique-provider resolution.
        other = self.bridge.create_session(str(self.workspace), "Other", model=ALT_MODEL, reasoning_effort="high", bind=False)
        self.assertEqual(other["model_provider"], "other")
        # The locked primary is eligible for quota fallback to the configured fallback provider.
        log_path = self.root / "quota-log.jsonl"
        with mock.patch.dict(os.environ, {"QUOTA_LOG": str(log_path), "QUOTA_FAIL_PROVIDER": "backup"}):
            bridge = self._make_bridge("primary-backup", primary="insufficient_quota")
            self.assertEqual(bridge.set_provider_policy("backup", "codex")["primary_provider"], "backup")
            created = bridge.create_session(str(self.workspace), "Quota", model=SLASH_MODEL, reasoning_effort="high", bind=True)
            self.assertEqual(created["model_provider"], "backup")
            sent = bridge.send_task("do work", created["session_id"])
            done = bridge.wait_session(sent["session_id"], 15)
        self.assertIs(done["completed"], True, done)
        self.assertEqual(done["model_provider"], "codex")
        self.assertEqual(done["provider_fallback"], {"from_provider": "backup", "to_provider": "codex", "reason": "quota_exhausted"})
        self.assertEqual([entry["provider"] for entry in self._log()], ["backup", "codex"])


if __name__ == "__main__":
    unittest.main()
