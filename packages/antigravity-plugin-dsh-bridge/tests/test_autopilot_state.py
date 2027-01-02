"""Unit tests for server/autopilot_state.py (stdlib only, fully isolated)."""

from __future__ import annotations

import contextlib
import io
import json
import io as _io
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request

SERVER_DIR = Path(__file__).resolve().parent.parent / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import autopilot_state as state  # noqa: E402

CLI = str(SERVER_DIR / "autopilot_state.py")


class _FakeResponse:
    def __init__(self, payload: object, status: int = 200) -> None:
        self._body = payload if isinstance(payload, (bytes, str)) else json.dumps(payload).encode("utf-8")
        if isinstance(self._body, str):
            self._body = self._body.encode("utf-8")
        self.status = status

    def getcode(self) -> int:
        return self.status

    def read(self, _limit: int = -1) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def run_cli(args: list[str], env: dict[str, str]) -> tuple[int, str, str]:
    """Invoke the CLI through its public main() and capture stdout/stderr."""
    import contextlib
    import io

    full_env = {"DSH_BRIDGE_AUTOPILOT_DIR": env["DSH_BRIDGE_AUTOPILOT_DIR"], **env}
    out, err = io.StringIO(), io.StringIO()
    lock = getattr(run_cli, "_lock", None)
    if lock is None:
        lock = run_cli._lock = threading.RLock()
    with lock, mock.patch.dict(os.environ, full_env, clear=False):
        with mock.patch.object(sys, "argv", ["autopilot_state.py", *args]):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = state.main(args)
    return code, out.getvalue(), err.getvalue()


def run_subprocess(args: list[str], env: dict[str, str]) -> tuple[int, str, str]:
    import subprocess

    full_env = {**os.environ, "DSH_BRIDGE_AUTOPILOT_DIR": env["DSH_BRIDGE_AUTOPILOT_DIR"]}
    for key in ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_PROJECT_ID", "ANTIGRAVITY_ENVIRONMENT_ID", "ANTIGRAVITY_CONVERSATION_ID", "http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        full_env.pop(key, None)
    full_env.update(env)
    done = subprocess.run([sys.executable, CLI, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", env=full_env, timeout=30)
    return done.returncode, done.stdout, done.stderr


class AutopilotStateTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="autopilot-state-test-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.autopilot = self.root / "autopilot"
        self.env = {"DSH_BRIDGE_AUTOPILOT_DIR": str(self.autopilot)}
        self.ws = self.root / "project-alpha"
        self.ws.mkdir()

    def call(self, *args: str, env: dict[str, str] | None = None) -> tuple[int, str, str]:
        return run_cli(list(args), {**self.env, **(env or {})})

    def state_file(self, workspace: Path | None = None) -> Path:
        return self.autopilot / f"{state.workspace_key(str(workspace or self.ws))}.json"

    def test_enable_status_update_lifecycle(self) -> None:
        code, out, _ = self.call("status", "--workspace", str(self.ws))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"enabled": False})
        self.assertFalse(self.autopilot.exists(), "status on disabled project must not create files")

        code, out, _ = self.call("enable", "--workspace", str(self.ws), "--mode", "interactive")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["state"]["mode"], "interactive")
        self.assertEqual(payload["state"]["commander"], "dsh-gemini")
        self.assertEqual(payload["state"]["repair_count"], 0)
        self.assertIsNone(payload["state"]["pause_reason"])
        self.assertNotIn("max_repairs", payload["state"])
        path = self.state_file()
        self.assertTrue(path.is_file())
        doc = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(doc["workspace_key"], state.workspace_key(str(self.ws)))
        self.assertEqual(doc["workspace"], state.normalize_workspace(str(self.ws)))

        code, out, _ = self.call("status", "--workspace", str(self.ws))
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["enabled"])

        code, out, _ = self.call("update", "--workspace", str(self.ws), "--mode", "autopilot", "--repair-count", "7", "--pause-reason", "waiting_human", "--patch", '{"context": {"last_branch": "feat/x", "progress": 3}}')
        self.assertEqual(code, 0)
        doc = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual((doc["mode"], doc["repair_count"], doc["pause_reason"]), ("autopilot", 7, "waiting_human"))
        self.assertEqual(doc["context"], {"last_branch": "feat/x", "progress": 3})

        code, out, _ = self.call("pause", "--workspace", str(self.ws), "--reason", "bridge_offline")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["pause_reason"], "bridge_offline")

        code, out, _ = self.call("disable", "--workspace", str(self.ws))
        self.assertEqual(code, 0)
        doc = json.loads(path.read_text(encoding="utf-8"))
        self.assertFalse(doc["enabled"])
        self.assertIsNone(doc["pause_reason"])
        code, out, _ = self.call("status", "--workspace", str(self.ws))
        self.assertEqual(json.loads(out)["enabled"], False)

        code, out, _ = self.call("enable", "--workspace", str(self.ws), "--mode", "autopilot")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["state"]["mode"], "autopilot")

    def test_update_repair_count_unbounded_beyond_two(self) -> None:
        self.call("enable", "--workspace", str(self.ws), "--mode", "autopilot")
        for expected in (3, 10, 99):
            code, out, _ = self.call("update", "--workspace", str(self.ws), "--patch", json.dumps({"repair_count": expected}))
            self.assertEqual(code, 0, out)
            self.assertEqual(json.loads(out)["state"]["repair_count"], expected)
        doc = json.loads(self.state_file().read_text(encoding="utf-8"))
        self.assertNotIn("max_repairs", doc)

    def test_sensitive_keys_rejected_without_corrupting_existing_state(self) -> None:
        self.call("enable", "--workspace", str(self.ws), "--mode", "interactive")
        path = self.state_file()
        before = path.read_text(encoding="utf-8")
        for patch in (
            {"dsh": {"api_key": "x"}},
            {"csrf_token": "v"},
            {"nested": [{"Authorization": "Bearer fake"}]},
            {"context": {"password": "p"}},
            {"APIKEY": "k"},
            {"provider_credential": "c"},
        ):
            code, out, _ = self.call("update", "--workspace", str(self.ws), "--patch", json.dumps(patch))
            self.assertEqual(code, 2, f"{patch} should be rejected: {out}")
            self.assertFalse(json.loads(out)["ok"])
            self.assertEqual(path.read_text(encoding="utf-8"), before, "existing state must stay byte-identical")
        leftovers = [item.name for item in self.autopilot.iterdir() if ".tmp" in item.name]
        self.assertEqual(leftovers, [])

        # Sensitive keys arriving through enable/update options are rejected too.
        code, _, _ = self.call("update", "--workspace", str(self.ws), "--patch", '{"Secret": "value"}')
        self.assertEqual(code, 2)
        self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_status_unenabled_creates_no_files_even_with_other_projects(self) -> None:
        other = self.root / "project-beta"
        other.mkdir()
        self.call("enable", "--workspace", str(other))
        code, out, _ = self.call("status", "--workspace", str(self.ws))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"enabled": False})
        self.assertFalse(self.state_file().exists())
        self.assertEqual([item.name for item in self.autopilot.glob("*.json")], [f"{state.workspace_key(str(other))}.json"])

    def test_status_without_any_directory_stays_clean(self) -> None:
        empty = self.root / "never-created"
        env = {"DSH_BRIDGE_AUTOPILOT_DIR": str(empty)}
        code, out, _ = run_cli(["status", "--workspace", str(self.ws)], env)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"enabled": False})
        self.assertFalse(empty.exists())

    def test_invalid_inputs_exit_2_without_writing(self) -> None:
        self.call("enable", "--workspace", str(self.ws))
        path = self.state_file()
        before = path.read_text(encoding="utf-8")
        cases = [
            ["enable", "--workspace", str(self.ws), "--mode", "bogus"],
            ["enable", "--workspace", str(self.ws), "--commander", "someone"],
            ["update", "--workspace", str(self.ws), "--mode", "bogus"],
            ["update", "--workspace", str(self.ws), "--commander", "someone"],
            ["update", "--workspace", str(self.ws), "--patch", "{not json"],
            ["update", "--workspace", str(self.ws), "--patch", "[1,2]"],
            ["update", "--workspace", str(self.ws), "--patch", "{}"],
            ["update", "--workspace", str(self.ws), "--repair-count", "-1"],
            ["handoff", "--workspace", str(self.ws), "--to", "someone"],
        ]
        for args in cases:
            with self.subTest(args=args):
                code, out, _ = self.call(*args)
                self.assertEqual(code, 2, out)
                self.assertFalse(json.loads(out)["ok"])
                self.assertEqual(path.read_text(encoding="utf-8"), before)
        self.assertEqual(sorted(p.name for p in self.autopilot.iterdir()), [path.name])
        # A fresh workspace with invalid mode must not create any file at all.
        fresh = self.root / "fresh-project"
        fresh.mkdir()
        code, _, _ = self.call("enable", "--workspace", str(fresh), "--mode", "bogus")
        self.assertEqual(code, 2)
        self.assertFalse(self.state_file(fresh).exists())

    def test_list_skips_corrupt_json_with_warning(self) -> None:
        self.call("enable", "--workspace", str(self.ws))
        bad = self.autopilot / "deadbeefdeadbeef.json"
        bad.write_text("{broken json", encoding="utf-8")
        code, out, err = self.call("list")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["projects"]), 1)
        self.assertTrue(any("deadbeefdeadbeef.json" in item for item in payload["warnings"]))
        self.assertIn("warning", err)

    def test_atomic_write_replaces_and_cleans_temp_on_failure(self) -> None:
        target = self.autopilot / "atomic.json"
        state.atomic_write_json(target, {"a": 1})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"a": 1})
        with mock.patch.object(state.os, "replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                state.atomic_write_json(target, {"a": 2})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"a": 1})
        self.assertEqual(sorted(p.name for p in self.autopilot.iterdir()), ["atomic.json"])

    def test_handoff_markdown_line_budget_and_readonly(self) -> None:
        self.call("enable", "--workspace", str(self.ws), "--mode", "autopilot", "--commander", "dsh-gemini")
        patch = {"context": {f"item_{i}": "细节" * 30 for i in range(30)}}
        self.call("update", "--workspace", str(self.ws), "--patch", json.dumps(patch))
        path = self.state_file()
        before = path.read_text(encoding="utf-8")
        code, out, _ = self.call("handoff", "--workspace", str(self.ws), "--format", "md")
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertLessEqual(len(lines), 40)
        self.assertGreater(len(lines), 5)
        self.assertIn("# dsh-bridge 交接单", out)
        self.assertIn("readonly", out)
        self.assertEqual(path.read_text(encoding="utf-8"), before, "readonly handoff must not modify state")
        self.assertEqual(json.loads(before)["commander"], "dsh-gemini")
        # 12 context items + 5 header + ag/none + 5 footer = 22 lines, well under budget.
        self.assertLess(len(lines), 30)

        code, out_json, _ = self.call("handoff", "--workspace", str(self.ws), "--format", "json")
        self.assertEqual(code, 0)
        payload = json.loads(out_json)
        self.assertEqual(payload["source"], "readonly")
        self.assertEqual(payload["state"]["commander"], "dsh-gemini")
        self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_handoff_to_transfers_ownership_atomically(self) -> None:
        self.call("enable", "--workspace", str(self.ws), "--mode", "autopilot", "--commander", "dsh-gemini")
        path = self.state_file()
        before = json.loads(path.read_text(encoding="utf-8"))
        self.assertIsNone(before["handoff_at"])
        code, out, _ = self.call("handoff", "--workspace", str(self.ws), "--to", "dsh-gemini", "--format", "json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["source"], "written")
        doc = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(doc["commander"], "dsh-gemini")
        self.assertIsNotNone(doc["handoff_at"])
        self.assertTrue(doc["handoff_at"].endswith("Z"))

        code, out, _ = self.call("handoff", "--workspace", str(self.ws), "--to", "antigravity", "--format", "md")
        self.assertEqual(code, 0)
        self.assertLessEqual(len(out.splitlines()), 40)
        doc = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(doc["commander"], "antigravity")
        self.assertGreaterEqual(doc["handoff_at"], before.get("handoff_at") or "")
        self.assertEqual([p.name for p in self.autopilot.iterdir()], [path.name], "no temp files left behind")

    def test_handoff_not_enabled_returns_error_exit_2(self) -> None:
        code, out, _ = self.call("handoff", "--workspace", str(self.ws))
        self.assertEqual(code, 2)
        self.assertFalse(json.loads(out)["ok"])
        self.assertFalse(self.autopilot.exists())

    def test_sync_ag_missing_env_degrades_without_index(self) -> None:
        for env in ({}, {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1"}, {"ANTIGRAVITY_CSRF_TOKEN": "only-csrf"}):
            for key in ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN"):
                os.environ.pop(key, None)
            with self.subTest(env=sorted(env)):
                env = {key: value for key, value in env.items()}
                code, out, _ = self.call("sync-ag", "--workspace", str(self.ws), env=env)
                self.assertEqual(code, 0)
                payload = json.loads(out)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["reason"], "ag_env_unavailable")
                self.assertFalse((self.autopilot / "antigravity_index.json").exists())
        self.assertFalse(self.autopilot.exists())

    def test_sync_ag_missing_env_does_not_damage_existing_index(self) -> None:
        self.call("enable", "--workspace", str(self.ws))
        index = self.autopilot / "antigravity_index.json"
        seed = {"version": 1, "synced_at": "2027-01-02T00:00:00Z", "conversations": [{"id": "c1"}]}
        state.atomic_write_json(index, seed)
        before = index.read_text(encoding="utf-8")
        code, out, _ = self.call("sync-ag", "--workspace", str(self.ws), env={})
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["reason"], "ag_env_unavailable")
        self.assertEqual(index.read_text(encoding="utf-8"), before)

    def test_sync_ag_request_failure_and_timeout_redact_csrf(self) -> None:
        self.call("enable", "--workspace", str(self.ws))
        secret = "CSRF-UNIT-TEST-" + "z9y8x7w6v5u4"
        address = "127.0.0.1:59999"
        env = {"ANTIGRAVITY_LS_ADDRESS": address, "ANTIGRAVITY_CSRF_TOKEN": secret}
        index = self.autopilot / "antigravity_index.json"
        for error in (OSError("connection refused"), TimeoutError("timed out"), ValueError("invalid json")):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(state, "_fetch_conversations", side_effect=error):
                    code, out, err = self.call("sync-ag", "--workspace", str(self.ws), env=env)
                self.assertEqual(code, 0)
                payload = json.loads(out)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["reason"], "ag_request_failed")
                self.assertNotIn(secret, out + err)
                self.assertNotIn(address, out + err)
                self.assertNotIn("Traceback", out + err)
                self.assertFalse(index.exists(), "failed sync must not create the index")

    def test_sync_ag_http_error_and_unreachable_redact_csrf(self) -> None:
        self.call("enable", "--workspace", str(self.ws))
        secret = "CSRF-UNIT-TEST-" + "a1b2c3d4e5f6"
        env = {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1", "ANTIGRAVITY_CSRF_TOKEN": secret}
        code, out, err = self.call("sync-ag", "--workspace", str(self.ws), env=env)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["reason"], "ag_request_failed")
        self.assertNotIn(secret, out + err)
        self.assertNotIn("Traceback", out + err)

        def raise_http(_opener: object, request: object, timeout: float) -> None:
            raise urllib.error.HTTPError(request.full_url if hasattr(request, "full_url") else "http://x", 500, f"server error {secret}", {}, _io.BytesIO(b""))

        with mock.patch.object(urllib.request.OpenerDirector, "open", raise_http):
            code, out, err = self.call("sync-ag", "--workspace", str(self.ws), env=env)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["reason"], "ag_request_failed")
        self.assertNotIn(secret, out + err)
        self.assertNotIn("Traceback", out + err)

    def test_sync_ag_invalid_json_and_nonlist_payload_degrade(self) -> None:
        self.call("enable", "--workspace", str(self.ws))
        secret = "CSRF-UNIT-TEST-" + "json0000000000"
        env = {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:59998", "ANTIGRAVITY_CSRF_TOKEN": secret}
        for payload in ("not-json {{{", {"conversations": "nope"}, []):
            with self.subTest(payload=str(payload)[:12]):
                with mock.patch.object(urllib.request.OpenerDirector, "open", return_value=_FakeResponse(payload)):
                    code, out, err = self.call("sync-ag", "--workspace", str(self.ws), env=env)
                self.assertEqual(code, 0)
                body = json.loads(out)
                self.assertFalse(body["ok"])
                self.assertEqual(body["reason"], "ag_request_failed")
                self.assertNotIn(secret, out + err)

    def test_sync_ag_whitelists_metadata_only(self) -> None:
        self.call("enable", "--workspace", str(self.ws))
        secret = "CSRF-UNIT-TEST-" + "whitelist0000"
        env = {
            "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:59997",
            "ANTIGRAVITY_CSRF_TOKEN": secret,
            "ANTIGRAVITY_PROJECT_ID": "proj-123",
            "ANTIGRAVITY_ENVIRONMENT_ID": "env-456",
            "ANTIGRAVITY_CONVERSATION_ID": "conv-789",
        }
        captured: dict[str, object] = {}

        def fake_open(_opener: object, request: object, timeout: float) -> _FakeResponse:
            captured["url"] = request.full_url
            captured["headers"] = {k.lower(): v for k, v in request.header_items()}
            captured["body"] = json.loads(request.data.decode("utf-8"))
            return _FakeResponse({"conversations": [
                {
                    "id": "conv-1", "metadata": {"projectId": "p1", "environmentId": "e1", "projectTitle": "secret-meta"},
                    "annotations": {"title": "修复登录", "archived": False}, "state": {"summary": "短期摘要", "runState": "RUN_STATE_IDLE", "updateTime": "2027-01-02T01:02:03Z"},
                    "messages": [{"text": "CHAT-RAW-TEXT-MUST-NOT-BE-STORED"}], "screenshot": "BASE64SHOT", "apiKey": "LEAK", "csrf": secret,
                },
                {"id": "conv-1", "metadata": {}, "annotations": {}, "state": {}},
                {"metadata": {}, "state": {}},
                {"conversationId": "conv-2", "title": "Legacy shape", "runState": "RUN_STATE_RUNNING", "updateTime": "2027-01-02T02:00:00Z", "projectId": "p2", "environmentId": "e2", "summary": "s"},
            ]})

        with mock.patch.object(urllib.request.OpenerDirector, "open", fake_open):
            code, out, err = self.call("sync-ag", "--workspace", str(self.ws), env=env)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(captured["url"], "http://127.0.0.1:59997/product.v1.ConversationService/ListConversations")
        self.assertEqual(captured["headers"]["x-antigravity-csrf-token"], secret)
        self.assertEqual(captured["headers"]["connect-protocol-version"], "1")
        self.assertEqual(captured["headers"]["content-type"], "application/json")
        self.assertEqual(captured["body"].get("pageSize"), 100)
        self.assertIs(captured["body"].get("includeArchived"), False)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["count"], 2)
        self.assertEqual(payload["index"], f"antigravity_index.{state.workspace_key(str(self.ws))}.json")
        self.assertEqual(payload["workspace_ids_recorded"], ["antigravity_conversation_id", "antigravity_environment_id", "antigravity_project_id"])

        scoped_index = self.autopilot / f"antigravity_index.{state.workspace_key(str(self.ws))}.json"
        self.assertTrue(scoped_index.is_file(), "sync-ag with --workspace must use the per-workspace index name")
        self.assertFalse((self.autopilot / "antigravity_index.json").exists(), "scoped sync must not write the global index")
        index_text = scoped_index.read_text(encoding="utf-8")
        index = json.loads(index_text)
        self.assertEqual(index["workspace_key"], state.workspace_key(str(self.ws)))
        self.assertEqual(len(index["conversations"]), 2)
        for item in index["conversations"]:
            self.assertEqual(set(item), set(state.INDEX_FIELDS))
            self.assertEqual(sorted(item), sorted(state.INDEX_FIELDS))
        self.assertEqual(index["conversations"][0], {
            "id": "conv-1", "title": "修复登录", "summary": "短期摘要", "runState": "RUN_STATE_IDLE",
            "updateTime": "2027-01-02T01:02:03Z", "projectId": "p1", "environmentId": "e1",
        })
        for forbidden in (secret, "CHAT-RAW-TEXT", "BASE64SHOT", "secret-meta", "LEAK", "apiKey", "screenshot", "messages"):
            self.assertNotIn(forbidden, index_text)
            self.assertNotIn(forbidden, out + err)

        # The project state record stores only non-sensitive IDs, never CSRF.
        state_text = self.state_file().read_text(encoding="utf-8")
        doc = json.loads(state_text)
        self.assertEqual(doc["antigravity_ids"], {
            "antigravity_project_id": "proj-123", "antigravity_environment_id": "env-456", "antigravity_conversation_id": "conv-789",
        })
        self.assertNotIn(secret, state_text)

    def test_sync_ag_without_workspace_does_not_touch_state(self) -> None:
        secret = "CSRF-UNIT-TEST-" + "noworkspace0"
        env = {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:59996", "ANTIGRAVITY_CSRF_TOKEN": secret, "ANTIGRAVITY_PROJECT_ID": "p1"}
        with mock.patch.object(urllib.request.OpenerDirector, "open", return_value=_FakeResponse({"conversations": []})):
            code, out, _ = self.call("sync-ag", env=env)
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["ok"])
        self.assertEqual([p.name for p in self.autopilot.iterdir()], ["antigravity_index.json"])
        self.assertFalse(self.state_file().exists())

    def test_parallel_writes_to_distinct_projects_isolated(self) -> None:
        projects = [self.root / f"parallel-{index}" for index in range(8)]
        for project in projects:
            project.mkdir()
        errors: list[BaseException] = []

        def worker(project: Path) -> None:
            try:
                for step in range(15):
                    code, out, err = run_cli(["enable", "--workspace", str(project), "--mode", "autopilot", "--commander", "antigravity"], self.env)
                    if code != 0:
                        raise AssertionError(f"enable failed: {out} {err}")
                    code, out, err = run_cli(["update", "--workspace", str(project), "--patch", json.dumps({"repair_count": step, "context": {"project": project.name, "step": step}})], self.env)
                    if code != 0:
                        raise AssertionError(f"update failed: {out} {err}")
            except BaseException as exc:  # noqa: BLE001 - collected and re-raised in main thread
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(project,)) for project in projects]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(errors, [])
        self.assertEqual(len({state.workspace_key(str(p)) for p in projects}), len(projects))
        files = sorted(self.autopilot.glob("*.json"))
        self.assertEqual(len(files), len(projects))
        for project in projects:
            doc = json.loads(self.state_file(project).read_text(encoding="utf-8"))
            self.assertEqual(doc["workspace"], state.normalize_workspace(str(project)))
            self.assertEqual(doc["context"]["project"], project.name)
            self.assertEqual(doc["repair_count"], 14)
            self.assertEqual(doc["commander"], "antigravity")
            self.assertEqual(doc["workspace_key"], state.workspace_key(str(project)))
        self.assertEqual([p for p in self.autopilot.iterdir() if ".tmp" in p.name], [])

    def test_windows_path_normalization_maps_same_key(self) -> None:
        variants = ["C:\\Work\\ProjectA\\", "c:/work/projecta", "C:/WORK/PROJECTA/", "c:\\work\\projecta", "//?/C:/Work/ProjectA/"]
        keys = {state.workspace_key(item) for item in variants}
        self.assertEqual(len(keys), 1, f"Windows variants must map to one key: {keys}")
        self.assertRegex(next(iter(keys)), r"^[0-9a-f]{16}$")
        self.assertNotEqual(state.workspace_key("C:\\Work\\ProjectA"), state.workspace_key("C:\\Work\\ProjectB"))
        self.assertEqual(state.workspace_key("/home/User/App/"), state.workspace_key("/home/User/App"))
        self.assertNotEqual(state.workspace_key("/home/User/App"), state.workspace_key("/home/User/Other"))

    def test_windows_case_variants_share_state_file(self) -> None:
        code, _, _ = self.call("enable", "--workspace", "C:\\Work\\ProjectA\\", "--mode", "interactive")
        self.assertEqual(code, 0)
        code, out, _ = self.call("status", "--workspace", "c:/work/projecta")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["enabled"])
        self.assertEqual(payload["workspace_key"], state.workspace_key("C:\\Work\\ProjectA"))
        self.assertEqual(len(list(self.autopilot.glob("*.json"))), 1)

    def test_sync_ag_subprocess_redacts_and_degrades(self) -> None:
        secret = "CSRF-SUBPROCESS-" + "abcdef123456"
        code, out, err = run_subprocess(["sync-ag"], {**self.env, "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1", "ANTIGRAVITY_CSRF_TOKEN": secret})
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["reason"], "ag_request_failed")
        self.assertNotIn(secret, out + err)
        self.assertNotIn("Traceback", out + err)
        self.assertFalse((self.autopilot / "antigravity_index.json").exists())

        code, out, err = run_subprocess(["sync-ag"], self.env)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["reason"], "ag_env_unavailable")

    def test_dsh_bridge_autopilot_dir_override_is_used(self) -> None:
        custom = self.root / "custom-state-dir"
        code, _, _ = run_subprocess(["enable", "--workspace", str(self.ws)], {"DSH_BRIDGE_AUTOPILOT_DIR": str(custom)})
        self.assertEqual(code, 0)
        self.assertTrue((custom / f"{state.workspace_key(str(self.ws))}.json").is_file())
        self.assertFalse(self.autopilot.exists())

    # --- P0-1: strict loopback address validation (no HTTP request on rejection) ---

    def test_sync_ag_rejects_unsafe_addresses_without_any_http_request(self) -> None:
        self.call("enable", "--workspace", str(self.ws))
        secret = "CSRF-ADDRESS-GUARD-" + "xyz987654321"
        bad_addresses = [
            "10.0.0.1:8080",
            "192.168.1.10:443",
            "203.0.113.5:80",
            "8.8.8.8:53",
            "[2001:db8::1]:8080",
            "example.com:8080",
            "http://example.com:8080",
            "https://127.0.0.1:8080",
            "ftp://127.0.0.1:8080",
            "user@" + "127.0.0.1:8080",
            "user:pass@" + "127.0.0.1:8080",
            "http://user:pass@" + "127.0.0.1:8080",
            "127.0.0.1:8080/path",
            "127.0.0.1:8080?x=1",
            "127.0.0.1:8080#frag",
            "127.0.0.1:99999",
            "127.0.0.1:0",
            "127.0.0.1:abc",
            "127.0.0.1",
            "localhost:http",
            "127.0.0.1:8080\\evil",
            "http://127.0.0.1:8080/extra",
        ]
        with mock.patch.object(urllib.request.OpenerDirector, "open", side_effect=AssertionError("HTTP request must not be sent for rejected address")) as open_mock:
            for address in bad_addresses:
                with self.subTest(address=address):
                    env = {"ANTIGRAVITY_LS_ADDRESS": address, "ANTIGRAVITY_CSRF_TOKEN": secret}
                    code, out, err = self.call("sync-ag", "--workspace", str(self.ws), env=env)
                    self.assertEqual(code, 0)
                    payload = json.loads(out)
                    self.assertFalse(payload["ok"])
                    self.assertEqual(payload["reason"], "ag_invalid_address")
                    self.assertNotIn(secret, out + err)
                    self.assertNotIn("Traceback", out + err)
        open_mock.assert_not_called()
        self.assertEqual(list(self.autopilot.glob("antigravity_index*")), [])

    def test_sync_ag_rejects_non_loopback_dns_resolution(self) -> None:
        self.call("enable", "--workspace", str(self.ws))
        secret = "CSRF-DNS-GUARD-" + "abc123abc123"
        resolver = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 8080))]
        with mock.patch.object(socket, "getaddrinfo", return_value=resolver) as dns_mock, \
                mock.patch.object(urllib.request.OpenerDirector, "open", side_effect=AssertionError("HTTP request must not be sent for non-loopback DNS")) as open_mock:
            code, out, err = self.call("sync-ag", env={"ANTIGRAVITY_LS_ADDRESS": "example.com:8080", "ANTIGRAVITY_CSRF_TOKEN": secret})
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["reason"], "ag_invalid_address")
        self.assertNotIn(secret, out + err)
        open_mock.assert_not_called()
        dns_mock.assert_called_once()

    def test_sync_ag_rejects_mixed_resolution_even_if_one_is_loopback(self) -> None:
        resolver = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 8080)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 8080)),
        ]
        with mock.patch.object(socket, "getaddrinfo", return_value=resolver), \
                mock.patch.object(urllib.request.OpenerDirector, "open", side_effect=AssertionError("must not request mixed-resolution host")) as open_mock:
            code, out, err = self.call("sync-ag", env={"ANTIGRAVITY_LS_ADDRESS": "localhost:8080", "ANTIGRAVITY_CSRF_TOKEN": "abcdef123456"})
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["reason"], "ag_invalid_address")
        open_mock.assert_not_called()

    def test_sync_ag_accepts_loopback_forms_and_forbids_redirects(self) -> None:
        seen: list[str] = []

        def fake_open(_opener: object, request: object, timeout: float) -> _FakeResponse:
            seen.append(request.full_url)
            return _FakeResponse({"conversations": []})

        secret = "abcdef123456"
        for address in ("127.0.0.1:8080", "http://127.0.0.1:8080", "localhost:8080", "127.0.0.2:8080", "[::1]:8080", "http://[::1]:8080"):
            with self.subTest(address=address):
                with mock.patch.object(urllib.request.OpenerDirector, "open", fake_open):
                    code, out, err = self.call("sync-ag", env={"ANTIGRAVITY_LS_ADDRESS": address, "ANTIGRAVITY_CSRF_TOKEN": secret})
                self.assertEqual(code, 0, out + err)
                self.assertTrue(json.loads(out)["ok"])
                self.assertTrue(seen[-1].endswith("/product.v1.ConversationService/ListConversations"), seen[-1])
                self.assertRegex(seen[-1], r"^http://(?:127\.0\.0\.\d+|\[::1\]):8080/")
        handler = state._NoRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, "Found", {}, "http://127.0.0.1:9/x"))

    # --- P0-2: value-level secret detection and context whitelist ---

    def test_secret_values_under_plain_keys_are_never_persisted(self) -> None:
        self.call("enable", "--workspace", str(self.ws))
        path = self.state_file()
        before = path.read_text(encoding="utf-8")
        samples = [
            "Bearer " + "eyJhbGciOiJIUzI1NiJ9.payload1234567890.sig1234567890",
            "eyJhbGciOiJIUzI1NiJ9." + "cGF5bG9hZDEyMzQ1Njc4OTA" + "." + "c2lnbmF0dXJlMTIzNDU2Nzg5MA",
            "sk-" + "proj-abcdef1234567890abcdef",
            "ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789",
            "AKIA" + "ABCDEFGHIJKLMNOP",
            "csrf=" + "abcdef1234567890",
            "x-antigravity-csrf-token: " + "abcdef1234567890",
            "api_key=" + "abcdef1234567890abcdef",
            "password: " + "supersecret12345",
        ]
        for sample in samples:
            for patch in ({"context": {"note": sample}}, {"pause_reason": sample}):
                with self.subTest(sample=sample[:10], patch=list(patch)):
                    code, out, err = self.call("update", "--workspace", str(self.ws), "--patch", json.dumps(patch))
                    self.assertEqual(code, 2, out)
                    payload = json.loads(out)
                    self.assertFalse(payload["ok"])
                    for fragment in (sample, sample[:12] if len(sample) > 12 else sample):
                        if fragment in ("Bearer ", "csrf=", "api_key=", "password: "):
                            continue
                        self.assertNotIn(fragment, out + err)
                    self.assertEqual(path.read_text(encoding="utf-8"), before)
        # Non-string context items and nested structures are rejected.
        for bad in ({"context": {"items": ["a"]}}, {"context": {"nested": {"x": 1}}}, {"context": {"k": "x" * 500}}, {"context": {"bad key!": "v"}}, {"context": "flat"}, {"unknown": 1}, {"workspace": "C:/elsewhere"}):
            with self.subTest(bad=str(bad)[:30]):
                code, out, _ = self.call("update", "--workspace", str(self.ws), "--patch", json.dumps(bad))
                self.assertEqual(code, 2, out)
                self.assertEqual(path.read_text(encoding="utf-8"), before)
        # Safe scalars still persist.
        code, out, _ = self.call("update", "--workspace", str(self.ws), "--patch", json.dumps({"context": {"branch": "feat/state", "step": 3, "done": False}}))
        self.assertEqual(code, 0, out)
        doc = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(doc["context"], {"branch": "feat/state", "step": 3, "done": False})

    def test_atomic_write_rejects_secret_values_defense_in_depth(self) -> None:
        target = self.autopilot / "direct.json"
        with self.assertRaises(state.StateError):
            state.atomic_write_json(target, {"note": "Bearer " + "abcdefghijklmnop"})
        self.assertFalse(target.exists())
        self.assertFalse(self.autopilot.exists())

    # --- P1-1: newline injection cannot bypass the 40-line budget ---

    def test_handoff_markdown_newline_injection_cannot_exceed_40_lines(self) -> None:
        self.call("enable", "--workspace", str(self.ws), "--mode", "autopilot")
        injected = "line1\nline2\r\nline3\rline4\n" * 4
        patch = {"context": {f"k{i}": f"{i}-{injected}" for i in range(20)}, "pause_reason": "a\nb\r\nc"}
        code, out, _ = self.call("update", "--workspace", str(self.ws), "--patch", json.dumps(patch))
        self.assertEqual(code, 0, out)
        code, out, _ = self.call("handoff", "--workspace", str(self.ws), "--format", "md")
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertLessEqual(len(lines), 40)
        self.assertIn("\\nline2\\r\\nline3\\rline4", out)
        self.assertIn("pause_reason: a\\nb\\r\\nc", out)
        # Even a corrupted state file with embedded newlines is rendered safely.
        path = self.state_file()
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["mode"] = "auto\nmode\r\ninjected"
        doc["context"] = {"evil\n- key": "v\nx" * 80}
        path.write_text(json.dumps(doc), encoding="utf-8")
        code, out, _ = self.call("handoff", "--workspace", str(self.ws), "--format", "md")
        self.assertEqual(code, 0)
        self.assertLessEqual(len(out.splitlines()), 40)

    # --- P1-2: write failure degrades to ag_write_failed without traceback ---

    def test_sync_ag_replace_failure_returns_ag_write_failed_and_keeps_old_index(self) -> None:
        self.call("enable", "--workspace", str(self.ws))
        secret = "CSRF-WRITE-FAIL-" + "keepme123456"
        env = {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:59995", "ANTIGRAVITY_CSRF_TOKEN": secret}
        index = self.autopilot / f"antigravity_index.{state.workspace_key(str(self.ws))}.json"
        old = {"version": 1, "synced_at": "old", "conversations": [{"id": "old-conv"}]}
        state.atomic_write_json(index, old)
        before = index.read_text(encoding="utf-8")
        response = {"conversations": [{"id": "new-1", "metadata": {}, "annotations": {"title": "new"}, "state": {"summary": "new"}}]}
        stderr = io.StringIO()
        stdout = io.StringIO()
        with mock.patch.dict(os.environ, {**self.env, **env}, clear=False), \
                mock.patch.object(state.os, "replace", side_effect=OSError("disk full: " + secret)) as replace_mock, \
                mock.patch.object(urllib.request.OpenerDirector, "open", return_value=_FakeResponse(response)), \
                mock.patch.object(sys, "argv", ["autopilot_state.py", "sync-ag", "--workspace", str(self.ws)]), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = state.main(["sync-ag", "--workspace", str(self.ws)])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["reason"], "ag_write_failed")
        self.assertNotIn(secret, stdout.getvalue() + stderr.getvalue())
        self.assertNotIn("Traceback", stdout.getvalue() + stderr.getvalue())
        self.assertEqual(index.read_text(encoding="utf-8"), before, "old index must stay byte-identical")
        self.assertEqual(sorted(p.name for p in self.autopilot.iterdir() if ".tmp" in p.name), [], "temp file must be cleaned")
        replace_mock.assert_called()

    def _run_second_replace_failure(self, index_exists: bool) -> None:
        self.call("enable", "--workspace", str(self.ws))
        secret = "CSRF-ROLLBACK-" + "keepme987654"
        env = {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:59990", "ANTIGRAVITY_CSRF_TOKEN": secret}
        index = self.autopilot / f"antigravity_index.{state.workspace_key(str(self.ws))}.json"
        state_file = self.state_file()
        old_state_bytes = state_file.read_bytes()
        old_state = json.loads(old_state_bytes.decode("utf-8"))
        if index_exists:
            old_index = {"version": 1, "synced_at": "old", "conversations": [{"id": "old-conv"}]}
            state.atomic_write_json(index, old_index)
            before_index = index.read_bytes()
        else:
            self.assertFalse(index.exists())
            before_index = None
        response = {
            "conversations": [{
                "id": "new-rollback-1",
                "metadata": {"projectId": "p-rb", "environmentId": "e-rb"},
                "annotations": {"title": "rollback title"},
                "state": {"summary": "rollback summary", "runState": "RUN_STATE_IDLE", "updateTime": "t-rb"},
            }],
        }
        real_replace = os.replace
        calls: list[tuple[str, str]] = []

        def flaky_replace(src: object, dst: object) -> None:
            calls.append((str(src), str(dst)))
            if len(calls) == 2:
                raise OSError("disk full: " + secret)
            real_replace(src, dst)

        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.dict(
            os.environ,
            {**self.env, **env, "ANTIGRAVITY_PROJECT_ID": "proj-rb", "ANTIGRAVITY_ENVIRONMENT_ID": "env-rb"},
            clear=False,
        ), \
                mock.patch.object(state.os, "replace", side_effect=flaky_replace) as replace_mock, \
                mock.patch.object(urllib.request.OpenerDirector, "open", return_value=_FakeResponse(response)), \
                mock.patch.object(sys, "argv", ["autopilot_state.py", "sync-ag", "--workspace", str(self.ws)]), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = state.main(["sync-ag", "--workspace", str(self.ws)])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["reason"], "ag_write_failed")
        self.assertTrue(payload["index_rolled_back"])
        self.assertNotIn(secret, stdout.getvalue() + stderr.getvalue())
        self.assertNotIn("Traceback", stdout.getvalue() + stderr.getvalue())
        replace_mock.assert_called()
        self.assertTrue(calls[1][1].endswith(f"{state.workspace_key(str(self.ws))}.json"))
        if before_index is None:
            self.assertEqual(len(calls), 2, "index write + failed state write; rollback removes the new file")
            self.assertFalse(index.exists(), "newly created index must be removed on rollback")
        else:
            self.assertEqual(len(calls), 3, "index write + failed state write + index rollback write")
            self.assertEqual(calls[2][1], str(index))
            self.assertEqual(index.read_bytes(), before_index, "old index must be restored byte-for-byte")
        self.assertEqual(state_file.read_bytes(), old_state_bytes, "old state must stay unchanged")
        self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["antigravity_ids"], old_state["antigravity_ids"])
        self.assertEqual(sorted(p.name for p in self.autopilot.iterdir() if ".tmp" in p.name), [])
        expected = [state_file.name] if before_index is None else [state_file.name, index.name]
        self.assertEqual(sorted(p.name for p in self.autopilot.iterdir()), sorted(expected))

    def test_sync_ag_second_replace_failure_rolls_back_existing_index(self) -> None:
        self._run_second_replace_failure(index_exists=True)

    def test_sync_ag_second_replace_failure_deletes_new_index(self) -> None:
        self._run_second_replace_failure(index_exists=False)

    def test_sync_ag_write_failure_also_covers_subprocess_stderr(self) -> None:
        secret = "CSRF-WRITE-SUB-" + "keepme654321"
        env = {**self.env, "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:59994", "ANTIGRAVITY_CSRF_TOKEN": secret}
        ok_response = _FakeResponse({"conversations": [{"id": "c1", "annotations": {"title": "t"}, "state": {"summary": "s", "runState": "RUN_STATE_IDLE", "updateTime": "t"}}]})
        script = (
            "import os, sys, urllib.request; sys.path.insert(0, r'" + str(SERVER_DIR) + "'); "
            "import autopilot_state as s; "
            "s._fetch_conversations = lambda address, csrf, timeout: [{'id': 'c1', 'annotations': {'title': 't ' + csrf}, 'state': {'summary': 's', 'runState': 'RUN_STATE_IDLE', 'updateTime': 't'}}]; "
            "s.os.replace = lambda *a, **k: (_ for _ in ()).throw(OSError('boom ' + os.environ['ANTIGRAVITY_CSRF_TOKEN'])); "
            "raise SystemExit(s.main(['sync-ag']))"
        )
        done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, encoding="utf-8", errors="replace", env={**os.environ, **env}, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        payload = json.loads(done.stdout)
        self.assertEqual(payload["reason"], "ag_write_failed")
        self.assertNotIn(secret, done.stdout + done.stderr)
        self.assertNotIn("Traceback", done.stdout + done.stderr)
        self.assertFalse((self.autopilot / "antigravity_index.json").exists())

    # --- P0-2: sync-ag title/summary redaction and truncation ---

    def test_sync_ag_redacts_secrets_in_title_and_summary_and_truncates(self) -> None:
        self.call("enable", "--workspace", str(self.ws))
        secret = "CSRF-IN-TITLE-" + "9988776655"
        fake_csrf = "csrf=" + "abcd1234efgh5678"
        bearer = "Bearer " + "abcdefghijklmnop123456"
        sk = "sk-" + "proj-abcdef1234567890abcdef"
        ghp = "ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789"
        akia = "AKIA" + "ABCDEFGHIJKLMNOP"
        jwt = "eyJhbGciOiJIUzI1NiJ9." + "cGF5bG9hZDEyMzQ1Njc4OTA" + "." + "c2lnbmF0dXJlMTIzNDU2Nzg5MA"
        long_text = "长文本" * 200
        response = {"conversations": [{
            "id": "conv-secret", "metadata": {"projectId": "p1", "environmentId": "e1"},
            "annotations": {"title": "标题 " + secret + " | " + bearer + " | " + jwt + " | " + long_text},
            "state": {"summary": "摘要 " + fake_csrf + " " + sk + " " + ghp + " " + akia + " " + secret + " " + long_text, "runState": "RUN_STATE_IDLE", "updateTime": "2027-01-02T00:00:00Z"},
        }]}
        env = {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:59993", "ANTIGRAVITY_CSRF_TOKEN": secret}
        with mock.patch.object(urllib.request.OpenerDirector, "open", return_value=_FakeResponse(response)):
            code, out, err = self.call("sync-ag", "--workspace", str(self.ws), env=env)
        self.assertEqual(code, 0, out + err)
        self.assertTrue(json.loads(out)["ok"])
        index = self.autopilot / f"antigravity_index.{state.workspace_key(str(self.ws))}.json"
        raw = index.read_text(encoding="utf-8")
        doc = json.loads(raw)
        item = doc["conversations"][0]
        self.assertLessEqual(len(item["title"]), 200)
        self.assertLessEqual(len(item["summary"]), 200)
        self.assertIn("[REDACTED]", item["title"])
        self.assertIn("[REDACTED]", item["summary"])
        self.assertIn("长文本", item["title"])
        for forbidden in (secret, "abcd1234efgh5678", "abcdefghijklmnop123456", "cGF5bG9hZDEyMzQ1Njc4OTA", "proj-abcdef1234567890abcdef", "ghp_abcdefghijklmnopqrstuvwxyz0123456789", "AKIAABCDEFGHIJKLMNOP"):
            self.assertNotIn(forbidden, raw, f"secret leaked into index: {forbidden[:8]}")
            self.assertNotIn(forbidden, out + err)
        self.assertNotIn("长文本" * 100, raw, "oversized model text must be truncated")

    # --- P1-3: per-workspace index isolation ---

    def test_sync_ag_indexes_are_isolated_per_workspace(self) -> None:
        other = self.root / "project-beta"
        other.mkdir()
        self.call("enable", "--workspace", str(self.ws))
        self.call("enable", "--workspace", str(other))
        secret = "CSRF-ISOLATION-" + "abcd12345678"
        env_a = {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:59992", "ANTIGRAVITY_CSRF_TOKEN": secret}
        env_b = {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:59992", "ANTIGRAVITY_CSRF_TOKEN": secret}
        resp_a = _FakeResponse({"conversations": [{"id": "alpha-only", "annotations": {"title": "A-title"}, "state": {"summary": "A-summary", "runState": "RUN_STATE_IDLE", "updateTime": "t-a"}}]})
        resp_b = _FakeResponse({"conversations": [{"id": "beta-only", "annotations": {"title": "B-title"}, "state": {"summary": "B-summary", "runState": "RUN_STATE_IDLE", "updateTime": "t-b"}}]})
        with mock.patch.object(urllib.request.OpenerDirector, "open", return_value=resp_a):
            code, out_a, _ = self.call("sync-ag", "--workspace", str(self.ws), env=env_a)
        self.assertEqual(code, 0, out_a)
        with mock.patch.object(urllib.request.OpenerDirector, "open", return_value=resp_b):
            code, out_b, _ = self.call("sync-ag", "--workspace", str(other), env=env_b)
        self.assertEqual(code, 0, out_b)
        key_a, key_b = state.workspace_key(str(self.ws)), state.workspace_key(str(other))
        self.assertNotEqual(key_a, key_b)
        file_a = self.autopilot / f"antigravity_index.{key_a}.json"
        file_b = self.autopilot / f"antigravity_index.{key_b}.json"
        self.assertTrue(file_a.is_file() and file_b.is_file())
        self.assertFalse((self.autopilot / "antigravity_index.json").exists())
        text_a, text_b = file_a.read_text(encoding="utf-8"), file_b.read_text(encoding="utf-8")
        self.assertIn("alpha-only", text_a)
        self.assertNotIn("beta-only", text_a)
        self.assertIn("beta-only", text_b)
        self.assertNotIn("alpha-only", text_b)
        self.assertEqual(json.loads(out_a)["index"], file_a.name)
        self.assertEqual(json.loads(out_b)["index"], file_b.name)

        # list exposes each project only its own index summary, never the other project's data.
        code, listing, _ = self.call("list")
        self.assertEqual(code, 0)
        payload = json.loads(listing)
        self.assertNotIn("alpha-only", listing)
        self.assertNotIn("beta-only", listing)
        by_key = {entry["file"]: entry for entry in payload["projects"]}
        entry_a = by_key[f"{key_a}.json"]
        entry_b = by_key[f"{key_b}.json"]
        self.assertEqual(entry_a["antigravity_index"]["count"], 1)
        self.assertEqual(entry_b["antigravity_index"]["count"], 1)
        self.assertNotIn("antigravity_index", payload)

        # A workspace without its own sync never sees another workspace's index.
        third = self.root / "project-gamma"
        third.mkdir()
        self.call("enable", "--workspace", str(third))
        code, listing, _ = self.call("list")
        by_key = {entry["file"]: entry for entry in json.loads(listing)["projects"]}
        self.assertNotIn("antigravity_index", by_key[f"{state.workspace_key(str(third))}.json"])

    def test_sync_ag_global_index_only_without_workspace(self) -> None:
        self.call("enable", "--workspace", str(self.ws))
        secret = "CSRF-GLOBAL-" + "xyz123456789"
        response = _FakeResponse({"conversations": [{"id": "global-only", "annotations": {"title": "G"}, "state": {"summary": "S", "runState": "RUN_STATE_IDLE", "updateTime": "t"}}]})
        with mock.patch.object(urllib.request.OpenerDirector, "open", return_value=response):
            code, out, _ = self.call("sync-ag", env={"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:59991", "ANTIGRAVITY_CSRF_TOKEN": secret})
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        self.assertEqual(payload["index"], "antigravity_index.json")
        self.assertIsNone(payload["workspace_key"])
        raw = (self.autopilot / "antigravity_index.json").read_text(encoding="utf-8")
        self.assertIn("global-only", raw)
        self.assertNotIn(secret, raw)
        self.assertEqual(list(self.autopilot.glob("antigravity_index.*.json")), [])


if __name__ == "__main__":
    unittest.main()
