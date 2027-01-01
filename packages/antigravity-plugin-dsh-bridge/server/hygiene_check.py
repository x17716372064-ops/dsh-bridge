#!/usr/bin/env python3
"""Read-only repository hygiene check (stdlib only).

Prints one JSON object. Exit codes: 0 clean, 1 findings, 2 bad arguments/path.
secret_hints entries contain only file/line/rule; matched text is never printed.
"""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv", ".test-build", "dist", "lib"})
MAX_SCAN_BYTES = 1024 * 1024
GIT_TIMEOUT_SECONDS = 5.0
RECOMMENDED_FILES = (".gitignore", ".editorconfig", ".gitattributes", "AGENTS.md")
BINARY_SUFFIXES = frozenset(""".png .jpg .jpeg .gif .webp .ico .bmp .pdf .zip .gz .bz2 .xz .7z .rar .jar .exe .dll
    .so .dylib .bin .pyc .pyo .o .a .class .woff .woff2 .ttf .otf .mp3 .mp4 .wav .mov
    .avi .mkv .sqlite .db .docx .xlsx .pptx""".split())
SECRET_PATTERNS = (
    ("sk-style-api-key", re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}")),
    ("bearer-token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("api-key-assignment", re.compile(r"(?i)\b(?:api[_-]?key|secret|token|password)\s*[:=]\s*[\"']?[A-Za-z0-9._~+/=-]{16,}")),
    ("github-token", re.compile(r"(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{30,}")),
    ("aws-access-key-id", re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Z0-9])")),
    ("private-key-block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)


class _UsageError(ValueError):
    pass


class _JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _UsageError(message)


def is_temp_file(name: str) -> bool:
    low = name.lower()
    return low.startswith((".tmp-", ".tmp.")) or low.endswith((".tmp", ".bak", ".rej", ".orig", "~")) or low in (".ds_store", "thumbs.db")


def unavailable_git_status() -> dict[str, Any]:
    return {"available": False, "clean": None, "entries": []}


def git_status(repo: Path, timeout: float = GIT_TIMEOUT_SECONDS) -> dict[str, Any]:
    # Optional locks are disabled so `git status` never refreshes/writes the index.
    command = ["git", "--no-optional-locks", "-C", str(repo), "-c", "core.fsmonitor=false", "status", "--porcelain=v1"]
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return unavailable_git_status()
    if done.returncode != 0:
        return unavailable_git_status()
    entries = [line for line in done.stdout.splitlines() if line.strip()]
    return {"available": True, "clean": not entries, "entries": entries}


def scan_text(text: str) -> list[tuple[int, str]]:
    return [
        (number, name) for number, line in enumerate(text.splitlines(), 1)
        for name, pattern in SECRET_PATTERNS if pattern.search(line)
    ]


def _scan_file(path: str, relative: str) -> tuple[list[dict[str, Any]], str]:
    if os.path.splitext(path)[1].lower() in BINARY_SUFFIXES:
        return [], "binary"
    try:
        if os.path.getsize(path) > MAX_SCAN_BYTES:
            return [], "large"
        with open(path, "rb") as handle:
            data = handle.read(MAX_SCAN_BYTES + 1)
    except OSError:
        return [], "unreadable"
    if len(data) > MAX_SCAN_BYTES:
        return [], "large"
    if b"\x00" in data[:8192]:
        return [], "binary"
    text = data.decode("utf-8", errors="replace")
    return [{"file": relative, "line": line, "rule": rule} for line, rule in scan_text(text)], ""


def scan_repository(repo: Path, git_timeout: float = GIT_TIMEOUT_SECONDS) -> dict[str, Any]:
    temp_files: list[str] = []
    secret_hints: list[dict[str, Any]] = []
    unreadable_dirs: list[str] = []
    skipped = {"binary": 0, "large": 0, "symlinks": 0, "unreadable": 0}
    scanned_files = 0

    def _on_walk_error(exc: OSError) -> None:
        raw_path = getattr(exc, "filename", None)
        if raw_path:
            relative_err = os.path.relpath(str(raw_path), repo).replace(os.sep, "/")
        else:
            relative_err = "."
        unreadable_dirs.append(relative_err)
        skipped["unreadable"] += 1

    for current, dirnames, filenames in os.walk(repo, followlinks=False, onerror=_on_walk_error):
        dirnames[:] = sorted(name for name in dirnames if name.lower() not in SKIP_DIRS and not os.path.islink(os.path.join(current, name)))
        relative_dir = os.path.relpath(current, repo).replace(os.sep, "/")
        inside_allowed_tmp = ".tmp" in relative_dir.lower().split("/")
        for filename in sorted(filenames):
            path = os.path.join(current, filename)
            relative = os.path.relpath(path, repo).replace(os.sep, "/")
            if os.path.islink(path):
                skipped["symlinks"] += 1
                continue
            if not os.path.isfile(path):
                continue
            if not inside_allowed_tmp and is_temp_file(filename):
                temp_files.append(relative)
            hints, skip_reason = _scan_file(path, relative)
            if skip_reason:
                skipped[skip_reason] += 1
            else:
                scanned_files += 1
                secret_hints.extend(hints)
    warnings = [f"missing recommended file: {name}" for name in RECOMMENDED_FILES if not (repo / name).is_file()]
    return {
        "ok": not temp_files and not secret_hints and not unreadable_dirs,
        "repo": str(repo),
        "temp_files": temp_files,
        "secret_hints": secret_hints,
        "unreadable_dirs": unreadable_dirs,
        "git_status": git_status(repo, git_timeout),
        "warnings": warnings,
        "scanned_files": scanned_files,
        "skipped_files": skipped,
    }


def _error_report(repo: object, message: str) -> dict[str, Any]:
    return {"ok": False, "repo": None if repo is None else str(repo), "error": message,
            "temp_files": [], "secret_hints": [], "git_status": unavailable_git_status(), "warnings": []}


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=True, indent=2) + "\n")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = _JsonArgumentParser(prog="hygiene_check.py", description="Read-only repository hygiene check.")
    parser.add_argument("--repo", default=".", help="repository directory to inspect (default: current directory)")
    try:
        args = parser.parse_args(argv)
    except _UsageError as exc:
        _emit(_error_report(None, str(exc)))
        return 2
    repo = Path(args.repo).expanduser()
    if not repo.is_dir():
        reason = "does not exist" if not repo.exists() else "is not a directory"
        _emit(_error_report(args.repo, f"repository path {reason}: {args.repo}"))
        return 2
    try:
        repo = repo.resolve()
    except OSError as exc:
        _emit(_error_report(args.repo, f"cannot access repository path: {exc}"))
        return 2
    report = scan_repository(repo)
    _emit(report)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
