"""Isolated unit tests for the Codex backend bridge.

Everything runs inside a temporary CODEX_HOME. The fake CLI is a local Python
script (wrapped in .cmd on Windows); no real codex binary or ~/.codex data is
read or written.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parent.parent / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_bridge  # noqa: E402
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


if __name__ == "__main__":
    unittest.main()
