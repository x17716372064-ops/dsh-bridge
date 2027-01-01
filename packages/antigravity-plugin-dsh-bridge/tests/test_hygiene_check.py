"""Tests for the read-only repository hygiene check CLI."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parent.parent / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))
import hygiene_check  # noqa: E402

SCRIPT = SERVER_DIR / "hygiene_check.py"
UNAVAILABLE = {"available": False, "clean": None, "entries": []}
RECOMMENDED = (".gitignore", ".editorconfig", ".gitattributes", "AGENTS.md")
SKIP_DIRS = (".git", "node_modules", "__pycache__", ".venv", "venv", ".test-build", "dist", "lib")
# Built at runtime so this test file itself never looks like a leaked credential.
FAKE_SK = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
FAKE_TOKEN = "eyJhbGciOiJIUzI1NiJ9." + "c2lnbmF0dXJl"


class HygieneCheckCliTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)

    def write(self, relative: str, text: str | bytes = "") -> Path:
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text) if isinstance(text, bytes) else path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def run_check(self, *extra: str, repo: Path | None = None):
        # Stop git's upward discovery so a directory under a repo host is still non-git.
        env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(self.repo.parent)}
        done = subprocess.run(
            [sys.executable, str(SCRIPT), "--repo", str(self.repo if repo is None else repo), *extra],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, env=env,
        )
        return done.returncode, json.loads(done.stdout), done

    def snapshot(self) -> dict[str, object]:
        return {
            path.relative_to(self.repo).as_posix(): (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest()) if path.is_file() else "dir"
            for path in sorted(self.repo.rglob("*"))
        }

    def test_detects_temp_files_without_deleting_them(self) -> None:
        for name in (".tmp-foo", "nested/debug.bak", "patch.rej"):
            self.write(name, "residue\n")
        before = self.snapshot()
        code, report, _ = self.run_check()
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertEqual(sorted(report["temp_files"]), [".tmp-foo", "nested/debug.bak", "patch.rej"])
        self.assertEqual(report["secret_hints"], [])
        self.assertEqual(before, self.snapshot())

    def test_secret_hints_never_echo_secret_or_source_line(self) -> None:
        self.write(
            "docs/leak.txt",
            "plain first line\nAuthorization: " + "Bearer " + FAKE_TOKEN + "\nprefix " + FAKE_SK + " suffix\n",
        )
        code, report, done = self.run_check()
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertEqual(
            report["secret_hints"],
            [
                {"file": "docs/leak.txt", "line": 2, "rule": "bearer-token"},
                {"file": "docs/leak.txt", "line": 3, "rule": "sk-style-api-key"},
            ],
        )
        for hint in report["secret_hints"]:
            self.assertEqual(set(hint), {"file", "line", "rule"})
        for fragment in (FAKE_SK, FAKE_SK[3:], FAKE_TOKEN, "c2lnbmF0dXJl", "Authorization", "plain first line"):
            with self.subTest(fragment=fragment[:6]):
                self.assertNotIn(fragment, done.stdout)

    def test_missing_or_file_path_exit_2_and_invalid_arguments_exit_2(self) -> None:
        plain_file = self.write("plain.txt", "x\n")
        for target in (self.repo / "does-not-exist", plain_file):
            with self.subTest(target=str(target)):
                code, report, done = self.run_check(repo=target)
                self.assertEqual(code, 2)
                self.assertFalse(report["ok"])
                self.assertIn("error", report)
                self.assertEqual(report["temp_files"], [])
                self.assertEqual(report["secret_hints"], [])
                self.assertEqual(report["git_status"], UNAVAILABLE)
                self.assertEqual(done.stderr, "")
        code, report, _ = self.run_check("--unknown-option")
        self.assertEqual((code, report["ok"], "error" in report), (2, False, True))

    def test_non_git_clean_directory_is_ok_and_untouched(self) -> None:
        self.write("ok.txt", "hello\n")
        self.write(".tmp/debug.bak", "allowed temporary workspace\n")
        before = self.snapshot()
        code, report, _ = self.run_check()
        self.assertEqual(code, 0)
        self.assertTrue(report["ok"])
        self.assertEqual(report["temp_files"], [])
        self.assertEqual(report["secret_hints"], [])
        self.assertEqual(report["warnings"], [f"missing recommended file: {name}" for name in RECOMMENDED])
        self.assertEqual(report["git_status"], UNAVAILABLE)
        self.assertEqual(before, self.snapshot())

    def test_skips_dependency_build_binary_and_large_files(self) -> None:
        for dirname in SKIP_DIRS:
            self.write(f"{dirname}/.tmp-marker", "residue\n")
            self.write(f"{dirname}/leak.txt", "Bearer " + FAKE_TOKEN + "\n")
        self.write("image.png", b"\x89PNG\r\n\x1a\n\x00" + FAKE_SK.encode())
        self.write("blob.dat", b"\x00\x01" + b"Bearer " + FAKE_TOKEN.encode())
        self.write("big.txt", ("padding " * 160000) + "\n" + FAKE_SK + "\n")
        self.assertGreater((self.repo / "big.txt").stat().st_size, 1024 * 1024)
        self.write("keep.txt", "ordinary\n")
        code, report, _ = self.run_check()
        self.assertEqual(code, 0)
        self.assertTrue(report["ok"])
        self.assertEqual(report["temp_files"], [])
        self.assertEqual(report["secret_hints"], [])
        self.assertEqual(report["scanned_files"], 1)
        self.assertEqual((report["skipped_files"]["binary"], report["skipped_files"]["large"]), (2, 1))

    def test_unreadable_directory_fails_instead_of_silent_skip(self) -> None:
        self.write("keep.txt", "ordinary\n")
        blocked = self.repo / "blocked"

        def fake_walk(_root, followlinks=False, onerror=None):
            if onerror is not None:
                onerror(PermissionError(13, "Permission denied", str(blocked)))
            return iter([(str(self.repo), [], ["keep.txt"])])

        with mock.patch.object(hygiene_check.os, "walk", side_effect=fake_walk):
            report = hygiene_check.scan_repository(self.repo)
            code = hygiene_check.main(["--repo", str(self.repo)])
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertEqual(report["unreadable_dirs"], ["blocked"])
        self.assertEqual(report["skipped_files"]["unreadable"], 1)


class GitStatusTests(unittest.TestCase):
    def test_porcelain_status_and_degradation(self) -> None:
        dirty = subprocess.CompletedProcess(["git"], 0, "?? debug.bak\n", "")
        with mock.patch.object(hygiene_check.subprocess, "run", return_value=dirty) as run:
            self.assertEqual(hygiene_check.git_status(Path("."), 1), {"available": True, "clean": False, "entries": ["?? debug.bak"]})
        self.assertEqual(run.call_args.kwargs["env"]["GIT_OPTIONAL_LOCKS"], "0")
        for failure in (subprocess.TimeoutExpired(["git"], 1), FileNotFoundError("git"), OSError("no git")):
            with self.subTest(failure=type(failure).__name__), mock.patch.object(
                hygiene_check.subprocess, "run", side_effect=failure
            ):
                self.assertEqual(hygiene_check.git_status(Path("."), 1), UNAVAILABLE)
