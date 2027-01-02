"""Tests for the read-only quality gate CLI (current git changes only)."""

from __future__ import annotations

import contextlib
import hashlib
import io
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
import quality_check  # noqa: E402

SCRIPT = SERVER_DIR / "quality_check.py"


class QualityCheckCliTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "-q")
        self.git("config", "user.email", "quality@example.invalid")
        self.git("config", "user.name", "Quality Test")
        self.git("commit", "--allow-empty", "-qm", "initial")

    def git_at(self, repo: Path, *args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
        if done.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} failed: {done.stderr}")
        return done.stdout

    def git(self, *args: str) -> str:
        return self.git_at(self.repo, *args)

    def write(self, relative: str, text: str | bytes = "") -> Path:
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text) if isinstance(text, bytes) else path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def comment_lines(self, count: int) -> str:
        return "\n".join(f"# line {index}" for index in range(1, count + 1)) + "\n"

    def run_check(self, *extra: str, repo: Path | None = None, env: dict[str, str] | None = None):
        target = self.repo if repo is None else repo
        # Stop upward discovery so a directory under a repo host is still non-git.
        run_env = {
            **os.environ,
            "GIT_CEILING_DIRECTORIES": str(Path(target).resolve().parent),
            "GIT_OPTIONAL_LOCKS": "0",
        }
        if env:
            run_env.update(env)
        done = subprocess.run(
            [sys.executable, str(SCRIPT), "--repo", str(target), *extra],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, env=run_env,
        )
        return done.returncode, json.loads(done.stdout), done

    def snapshot(self) -> dict[str, object]:
        return {
            path.relative_to(self.repo).as_posix(): (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
            if path.is_file() else "dir"
            for path in sorted(self.repo.rglob("*"))
        }

    def test_detects_silent_catches_and_never_echoes_source(self) -> None:
        self.write("src/app.py", "def keep():\n    return 1\n")
        self.git("add", "src/app.py")
        self.git("commit", "-qm", "add app")
        self.write("src/app.py", (
            "def keep():\n"
            "    return 1\n"
            "\n"
            "\n"
            "def g():\n"
            "    try:\n"
            "        risky_payload()\n"
            "    except Exception:\n"
            "        pass\n"
            "\n"
            "\n"
            "def h():\n"
            "    try:\n"
            "        risky_single()\n"
            "    except ValueError: pass\n"
        ))
        self.write("web/app.js", (
            "try { riskyOne(); } catch (e) {}\n"
            "try { riskyTwo(); } catch (e) { return null; }\n"
            "try {\n"
            "  riskyThree();\n"
            "} catch (e) {\n"
            "}\n"
            "try {\n"
            "  riskyFour();\n"
            "} catch (e) {\n"
            "  return null;\n"
            "}\n"
        ))
        before = self.snapshot()
        code, report, done = self.run_check()
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertTrue(report["git_available"])
        expected = [
            {"file": "src/app.py", "line": 8, "rule": "python-silent-except"},
            {"file": "src/app.py", "line": 15, "rule": "python-silent-except"},
            {"file": "web/app.js", "line": 1, "rule": "js-empty-catch"},
            {"file": "web/app.js", "line": 2, "rule": "js-catch-return-null"},
            {"file": "web/app.js", "line": 5, "rule": "js-empty-catch"},
            {"file": "web/app.js", "line": 9, "rule": "js-catch-return-null"},
        ]
        self.assertEqual(report["silent_catches"], expected)
        self.assertEqual(report["diff_lines"], 24)
        self.assertEqual(report["warnings"], [])
        for finding in report["silent_catches"]:
            self.assertEqual(set(finding), {"file", "line", "rule"})
        for fragment in (
            "risky_payload", "risky_single", "riskyOne", "riskyTwo", "riskyThree", "riskyFour",
            "return null", "ValueError", "except Exception",
        ):
            with self.subTest(fragment=fragment):
                self.assertNotIn(fragment, done.stdout)
        self.assertEqual(done.stderr, "")
        self.assertEqual(before, self.snapshot())

    def test_old_except_headers_with_new_silent_bodies_are_detected(self) -> None:
        self.write("src/old.py", (
            "def keep():\n"
            "    try:\n"
            "        risky_old()\n"
            "    except Exception:\n"
            "        cleanup_old()\n"
        ))
        self.write("web/old.js", (
            "function keep() {\n"
            "  try {\n"
            "    riskyOld();\n"
            "  } catch (e) {\n"
            "    reportOld(e);\n"
            "  }\n"
            "}\n"
        ))
        self.git("add", "-A")
        self.git("commit", "-qm", "legacy handlers")
        self.write("src/old.py", (
            "def keep():\n"
            "    try:\n"
            "        risky_old()\n"
            "    except Exception:\n"
            "        pass\n"
        ))
        self.write("web/old.js", (
            "function keep() {\n"
            "  try {\n"
            "    riskyOld();\n"
            "  } catch (e) {\n"
            "    return null;\n"
            "  }\n"
            "}\n"
        ))
        code, report, done = self.run_check()
        self.assertEqual(code, 1)
        self.assertEqual(
            report["silent_catches"],
            [
                {"file": "src/old.py", "line": 5, "rule": "python-silent-except"},
                {"file": "web/old.js", "line": 5, "rule": "js-catch-return-null"},
            ],
        )
        self.assertEqual(report["diff_lines"], 4)
        for fragment in ("risky_old", "riskyOld", "cleanup_old", "reportOld", "return null", "pass"):
            with self.subTest(fragment=fragment):
                self.assertNotIn(fragment, done.stdout)

    def test_only_current_changes_are_checked(self) -> None:
        legacy = "def legacy():\n    try:\n        risky_old()\n    except Exception:\n        pass\n"
        self.write("src/old.py", legacy)
        self.git("add", "-A")
        self.git("commit", "-qm", "legacy commit")
        code, report, _ = self.run_check()
        self.assertEqual((code, report["ok"], report["git_available"]), (0, True, True))
        self.assertEqual(report["silent_catches"], [])
        self.assertEqual((report["diff_lines"], report["touched_modules"]), (0, 0))

        self.write("src/old.py", legacy + "\ndef ok():\n    return 1\n")
        self.write("src/new.py", "try:\n    risky_new()\nexcept Exception:\n    pass\n")
        code, report, done = self.run_check()
        self.assertEqual(code, 1)
        self.assertEqual(report["silent_catches"], [{"file": "src/new.py", "line": 3, "rule": "python-silent-except"}])
        self.assertEqual((report["diff_lines"], report["touched_modules"]), (7, 1))
        self.assertNotIn("risky_new", done.stdout)
        self.assertNotIn("risky_old", done.stdout)

    def test_unborn_head_repository_counts_staged_worktree_and_untracked(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name)
        self.git_at(repo, "init", "-q")
        self.git_at(repo, "config", "user.email", "unborn@example.invalid")
        self.git_at(repo, "config", "user.name", "Unborn")
        (repo / "pkg").mkdir()
        (repo / "pkg" / "a.py").write_text("x = 1\n", encoding="utf-8", newline="\n")
        self.git_at(repo, "add", "pkg/a.py")
        silent = "try:\n    x()\nexcept Exception:\n    pass\n"
        (repo / "pkg" / "a.py").write_text(silent, encoding="utf-8", newline="\n")
        (repo / "pkg" / "b.py").write_text(silent, encoding="utf-8", newline="\n")
        code, report, _ = self.run_check(repo=repo)
        self.assertEqual(code, 1)
        self.assertTrue(report["git_available"])
        # staged +1; index -> worktree +4/-1; untracked b.py +4.
        self.assertEqual(report["diff_lines"], 10)
        self.assertEqual(report["touched_modules"], 1)
        self.assertEqual(
            report["silent_catches"],
            [
                {"file": "pkg/a.py", "line": 3, "rule": "python-silent-except"},
                {"file": "pkg/b.py", "line": 3, "rule": "python-silent-except"},
            ],
        )

    def test_threshold_warnings_and_strict_exit(self) -> None:
        for name, count in (("m1/a.py", 200), ("m2/b.py", 200), ("m3/c.py", 200), ("m4/d.py", 600)):
            self.write(name, self.comment_lines(count))
        code, report, _ = self.run_check()
        self.assertEqual(code, 0)
        self.assertTrue(report["ok"])
        self.assertFalse(report["strict"])
        self.assertEqual(report["diff_lines"], 1200)
        self.assertEqual(report["touched_modules"], 4)
        self.assertEqual(report["modules"], ["m1", "m2", "m3", "m4"])
        self.assertEqual(report["oversized_files"], [{"file": "m4/d.py", "lines": 600}])
        self.assertEqual(report["silent_catches"], [])
        warnings = "\n".join(report["warnings"])
        self.assertIn("diff_lines 1200 exceeds max-diff-lines 400", warnings)
        self.assertIn("touched_modules 4 exceeds max-modules 3", warnings)
        self.assertIn("m4/d.py", warnings)
        self.assertIn("exceeds max-file-lines 500", warnings)

        code, strict_report, _ = self.run_check("--strict")
        self.assertEqual(code, 1)
        self.assertTrue(strict_report["ok"] is False)
        self.assertTrue(strict_report["strict"])
        self.assertEqual(strict_report["warnings"], report["warnings"])

    def test_thresholds_configurable_and_boundary_inclusive(self) -> None:
        self.write("pkg/a.py", self.comment_lines(5))
        code, report, _ = self.run_check(
            "--max-diff-lines", "5", "--max-modules", "1", "--max-file-lines", "5"
        )
        self.assertEqual((code, report["ok"], report["warnings"]), (0, True, []))
        code, report, _ = self.run_check("--max-diff-lines", "4", "--max-file-lines", "4")
        self.assertEqual((code, report["ok"]), (0, True))
        self.assertEqual(report["oversized_files"], [{"file": "pkg/a.py", "lines": 5}])
        self.assertEqual(len(report["warnings"]), 2)
        code, report, _ = self.run_check("--strict", "--max-diff-lines", "4", "--max-file-lines", "4")
        self.assertEqual((code, report["ok"]), (1, False))
        code, report, _ = self.run_check("--max-modules", "0")
        self.assertEqual(code, 0)
        self.assertTrue(any("touched_modules 1 exceeds max-modules 0" in item for item in report["warnings"]))

    def test_module_boundaries_follow_parent_directories(self) -> None:
        for name in ("pkg/one/a.py", "pkg/two/b.py", "pkg/three/c.py", "pkg/four/d.py"):
            self.write(name, "x = 1\n")
        code, report, _ = self.run_check()
        self.assertEqual(code, 0)
        self.assertEqual(report["touched_modules"], 4)
        self.assertEqual(report["modules"], ["pkg/four", "pkg/one", "pkg/three", "pkg/two"])
        self.assertEqual(report["warnings"], ["touched_modules 4 exceeds max-modules 3"])

    def test_non_git_directory_returns_structured_error(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        nongit = Path(tmp.name)
        (nongit / "app.py").write_text("try:\n    x()\nexcept Exception:\n    pass\n", encoding="utf-8", newline="\n")
        before = sorted(str(path.relative_to(nongit)) for path in nongit.rglob("*"))
        code, report, done = self.run_check(repo=nongit)
        self.assertEqual(code, 2)
        self.assertFalse(report["ok"])
        self.assertFalse(report["git_available"])
        self.assertIn("error", report)
        self.assertEqual(report["warnings"], [])
        self.assertEqual(report["silent_catches"], [])
        self.assertEqual((report["diff_lines"], report["touched_modules"]), (0, 0))
        self.assertEqual(done.stderr, "")
        self.assertEqual(before, sorted(str(path.relative_to(nongit)) for path in nongit.rglob("*")))

    def test_invalid_paths_and_arguments_exit_2(self) -> None:
        plain_file = self.write("plain.txt", "x\n")
        for target in (self.repo / "does-not-exist", plain_file):
            with self.subTest(target=str(target)):
                code, report, done = self.run_check(repo=target)
                self.assertEqual(code, 2)
                self.assertFalse(report["ok"])
                self.assertIn("error", report)
                self.assertFalse(report["git_available"])
                self.assertEqual(report["warnings"], [])
                self.assertEqual(report["silent_catches"], [])
                self.assertEqual(done.stderr, "")
        for extra in (("--unknown-option",), ("--max-diff-lines", "abc"), ("--max-modules", "-1")):
            with self.subTest(extra=extra):
                code, report, done = self.run_check(*extra)
                self.assertEqual(code, 2)
                self.assertFalse(report["ok"])
                self.assertIn("error", report)
                self.assertEqual(done.stderr, "")

    def test_missing_git_executable_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_bin = Path(tmp) / "empty-bin"
            empty_bin.mkdir()
            code, report, done = self.run_check(env={"PATH": str(empty_bin)})
        self.assertEqual(code, 2)
        self.assertFalse(report["ok"])
        self.assertFalse(report["git_available"])
        self.assertIn("git", report["error"])
        self.assertEqual(report["warnings"], [])
        self.assertEqual(done.stderr, "")

    def test_timeout_returns_structured_error_and_exit_2(self) -> None:
        with mock.patch.object(
            quality_check.subprocess, "run", side_effect=subprocess.TimeoutExpired(["git"], 1)
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = quality_check.main(["--repo", str(self.repo)])
        report = json.loads(out.getvalue())
        self.assertEqual(code, 2)
        self.assertFalse(report["ok"])
        self.assertFalse(report["git_available"])
        self.assertIn("timed out", report["error"])
        self.assertEqual(report["warnings"], [])

    def test_skips_dependency_build_and_binary_files(self) -> None:
        for dirname in ("node_modules", "__pycache__", ".test-build", "dist", "lib"):
            self.write(f"{dirname}/bad.py", "try:\n    x()\nexcept Exception:\n    pass\n")
        self.write("blob.py", b"\x00\x01" + b"try:\n    x()\nexcept Exception:\n    pass\n")
        code, report, done = self.run_check()
        self.assertEqual(code, 0)
        self.assertTrue(report["ok"])
        self.assertTrue(report["git_available"])
        self.assertEqual(report["silent_catches"], [])
        self.assertEqual((report["diff_lines"], report["touched_modules"]), (0, 0))
        self.assertEqual(report["skipped_files"]["binary"], 1)
        self.assertEqual(done.stderr, "")

    def test_large_source_is_still_counted_and_warned(self) -> None:
        self.write("big.py", self.comment_lines(120000) + "try:\n    x()\nexcept Exception:\n    pass\n")
        self.assertGreater((self.repo / "big.py").stat().st_size, 1024 * 1024)
        code, report, _ = self.run_check()
        self.assertEqual(code, 0)
        self.assertTrue(report["ok"])
        self.assertEqual(report["skipped_files"]["large"], 1)
        self.assertEqual(report["silent_catches"], [])
        self.assertEqual(report["diff_lines"], 120004)
        self.assertEqual(report["touched_modules"], 1)
        self.assertEqual(len(report["oversized_files"]), 1)
        self.assertIn("big.py", report["oversized_files"][0]["file"])
        self.assertGreater(report["oversized_files"][0]["bytes"], 1024 * 1024)
        warnings = "\n".join(report["warnings"])
        self.assertIn("exceeds 1 MiB scan limit", warnings)
        self.assertIn("exceeds max-file-lines 500", warnings)
        code, strict_report, _ = self.run_check("--strict")
        self.assertEqual((code, strict_report["ok"]), (1, False))
        self.assertEqual(strict_report["warnings"], report["warnings"])

    def test_invalid_utf8_is_reported_and_strict_fails(self) -> None:
        self.write("src/bad.py", b"x = 1  # \xff\n")
        code, report, _ = self.run_check()
        self.assertEqual(code, 0)
        self.assertTrue(report["ok"])
        self.assertEqual(report["encoding_errors"], ["src/bad.py"])
        self.assertEqual(report["skipped_files"]["encoding"], 1)
        self.assertIn("src/bad.py is not valid UTF-8", "\n".join(report["warnings"]))
        code, strict_report, _ = self.run_check("--strict")
        self.assertEqual((code, strict_report["ok"]), (1, False))
        self.assertEqual(strict_report["warnings"], report["warnings"])

    def test_changed_path_guard_rejects_escape_and_symlinks(self) -> None:
        for raw in ("../outside.py", "/outside.py", "C:/outside.py", "a\\b.py", "a/../b.py"):
            with self.subTest(raw=raw):
                with self.assertRaises(quality_check._CheckError):
                    quality_check._normalize_changed_path(raw)
        self.write("pkg/link.py", "x = 1\n")
        with mock.patch.object(quality_check.Path, "is_symlink", return_value=True):
            with self.assertRaises(quality_check._CheckError):
                quality_check._safe_path(self.repo.resolve(), "pkg/link.py")


class GitAvailabilityTests(unittest.TestCase):
    def test_git_missing_and_timeout_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            quality_check.subprocess, "run", side_effect=FileNotFoundError("git")
        ):
            report = quality_check.check_repository(Path(tmp))
        self.assertFalse(report["ok"])
        self.assertFalse(report["git_available"])
        self.assertIn("git", report["error"])
        self.assertEqual(report["warnings"], [])
        self.assertEqual(report["silent_catches"], [])

    def test_git_calls_disable_optional_locks(self) -> None:
        failed = subprocess.CompletedProcess(["git"], 1, "", "")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            quality_check.subprocess, "run", return_value=failed
        ) as run:
            report = quality_check.check_repository(Path(tmp))
        self.assertFalse(report["ok"])
        self.assertFalse(report["git_available"])
        self.assertTrue(report["error"])
        self.assertEqual(run.call_args.kwargs["env"]["GIT_OPTIONAL_LOCKS"], "0")
        self.assertIn("--no-optional-locks", run.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
