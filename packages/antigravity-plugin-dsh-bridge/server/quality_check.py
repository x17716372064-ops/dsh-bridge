#!/usr/bin/env python3
"""Read-only quality gate for the current git changes (stdlib only).
Prints one JSON object. Exit codes: 0 clean (or non-strict threshold warnings),
1 silent catches or --strict threshold warnings, 2 bad arguments/path or a git
failure. silent_catches entries contain only file/line/rule; source text is never printed.
"""
from __future__ import annotations
import argparse, ast, json, os, re, subprocess, sys
from bisect import bisect_right
from pathlib import Path
from typing import Any
SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".test-build", "dist", "lib"})
MAX_SCAN_BYTES = 1024 * 1024
GIT_TIMEOUT_SECONDS = 5.0
PYTHON_EXTENSIONS = frozenset({".py", ".pyw"})
JS_EXTENSIONS = frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"})
SOURCE_EXTENSIONS = PYTHON_EXTENSIONS | JS_EXTENSIONS
BINARY_SUFFIXES = frozenset(""".png .jpg .jpeg .gif .webp .ico .bmp .pdf .zip .gz .bz2 .xz .7z .rar .jar .exe .dll
    .so .dylib .bin .pyc .pyo .o .a .class .woff .woff2 .ttf .otf .mp3 .mp4 .wav .mov
    .avi .mkv .sqlite .db .docx .xlsx .pptx""".split())
HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
JS_CATCH_TOKEN = re.compile(r"\bcatch\b")
_JS_REGEX_PREV = frozenset("([{:;,=!?&|+-*%^~<>")
_JS_REGEX_KEYWORDS = frozenset({
    "return", "case", "throw", "typeof", "void", "delete", "in", "instanceof", "of", "yield", "await", "else", "do",
})
class _UsageError(ValueError):
    pass
class _CheckError(RuntimeError):
    pass
class _JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _UsageError(message)
def _non_negative_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {value}") from exc
    if number < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0: {value}")
    return number
def _empty_report(repo: object, strict: bool = False) -> dict[str, Any]:
    return {
        "ok": True, "repo": None if repo is None else str(repo), "git_available": False,
        "diff_lines": 0, "touched_modules": 0, "modules": [], "warnings": [],
        "oversized_files": [], "silent_catches": [], "encoding_errors": [], "parse_errors": [],
        "strict": bool(strict),
        "skipped_files": {"binary": 0, "large": 0, "unreadable": 0, "symlink": 0,
                          "encoding": 0, "encoding_errors": 0, "parse_error": 0},
    }
def _error_report(repo: object, message: str) -> dict[str, Any]:
    report = _empty_report(repo)
    report.update(ok=False, error=message)
    return report
def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=True, indent=2) + "\n")
    sys.stdout.flush()
def _is_skipped(relative: str) -> bool:
    parts = [part for part in relative.split("/") if part]
    return any(part in SKIP_DIRS for part in parts[:-1]) or Path(relative).suffix.lower() in BINARY_SUFFIXES
def _module_of(relative: str) -> str:
    return relative.rsplit("/", 1)[0] if "/" in relative else "."
def _normalize_changed_path(relative: str) -> str:
    if not relative or "\\" in relative or relative.startswith("/") or re.match(r"^[A-Za-z]:", relative):
        raise _CheckError("unsafe changed path rejected")
    if any(part in ("", ".", "..") for part in relative.split("/")):
        raise _CheckError("unsafe changed path rejected")
    return relative
def _safe_path(root: Path, relative: str) -> Path:
    current = root
    for part in _normalize_changed_path(relative).split("/"):
        current = current / part
        if current.is_symlink():
            raise _CheckError("symlink changed path rejected")
    try:
        resolved = current.resolve(strict=False)
    except OSError as exc:
        raise _CheckError("cannot resolve changed path") from exc
    if resolved != root and root not in resolved.parents:
        raise _CheckError("changed path escapes repository root")
    return resolved
def _probe_file(path: Path) -> dict[str, Any]:
    """Count lines/bytes without loading large files; decode small files strictly."""
    result: dict[str, Any] = {"text": None, "bytes": 0, "lines": 0, "reason": "unreadable"}
    if not path.is_file():
        return result
    total = newlines = 0
    last = b""
    has_nul = False
    chunks: list[bytes] = []
    try:
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                newlines += chunk.count(b"\n")
                last = chunk[-1:]
                has_nul = has_nul or b"\x00" in chunk
                if total <= MAX_SCAN_BYTES:
                    chunks.append(chunk)
    except OSError:
        return result
    result.update(bytes=total, lines=newlines + (1 if total and last != b"\n" else 0))
    if has_nul:
        result["reason"] = "binary"
    elif total > MAX_SCAN_BYTES:
        result["reason"] = "large"
    else:
        try:
            result["text"] = b"".join(chunks).decode("utf-8")
            result["reason"] = ""
        except UnicodeDecodeError:
            result["reason"] = "encoding"
    return result
def _record_oversized(report: dict[str, Any], relative: str, info: dict[str, Any], max_file_lines: int) -> None:
    if info["lines"] <= max_file_lines and info["bytes"] <= MAX_SCAN_BYTES:
        return
    item: dict[str, Any] = {"file": relative, "lines": info["lines"]}
    if info["bytes"] > MAX_SCAN_BYTES:
        item["bytes"] = info["bytes"]
    report["oversized_files"].append(item)
def _mask_js(text: str) -> str:
    """Blank strings, comments and regex literals while preserving offsets/newlines."""
    def blank(segment: str) -> str:
        return "".join(ch if ch in "\r\n" else " " for ch in segment)
    out: list[str] = []; i = 0; n = len(text); prev = ""; word = ""
    while i < n:
        ch = text[i]; start = i; nxt = text[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt in ("/", "*"):
            if nxt == "/":
                j = i + 2
                while j < n and text[j] not in "\r\n": j += 1
            else:
                j = text.find("*/", i + 2); j = n if j < 0 else j + 2
            out.append(blank(text[start:j])); i = j; continue
        if ch in "'\"`":
            j = i + 1
            while j < n:
                if text[j] == "\\": j += 2; continue
                if text[j] == ch: j += 1; break
                j += 1
            i = min(j, n); out.append(blank(text[start:i])); prev = ch; word = ""; continue
        if ch == "/" and (not prev or prev in _JS_REGEX_PREV or word in _JS_REGEX_KEYWORDS):
            j = i + 1; in_class = False
            while j < n:
                char = text[j]
                if char == "\\": j += 2; continue
                if char == "[": in_class = True
                elif char == "]": in_class = False
                elif char == "/" and not in_class: j += 1; break
                elif char in "\r\n": break
                j += 1
            while j < n and (text[j].isalpha() or text[j] == "_"): j += 1
            i = min(j, n); out.append(blank(text[start:i])); prev = "/"; word = ""; continue
        out.append(ch)
        if ch.isalnum() or ch in "_$": word += ch
        elif not ch.isspace(): word = ""
        if not ch.isspace(): prev = ch
        i += 1
    return "".join(out)
def _line_of(line_starts: list[int], offset: int) -> int:
    return bisect_right(line_starts, offset)
def _js_catch_handlers(masked: str) -> list[tuple[int, int, str]]:
    line_starts = [0] + [match.end() for match in re.finditer("\n", masked)]
    handlers: list[tuple[int, int, str]] = []
    for match in JS_CATCH_TOKEN.finditer(masked):
        before = match.start() - 1
        while before >= 0 and masked[before].isspace(): before -= 1
        if before < 0 or masked[before] != "}": continue
        depth = 0; open_index = -1; k = before
        while k >= 0:
            if masked[k] == "}": depth += 1
            elif masked[k] == "{":
                depth -= 1
                if depth == 0: open_index = k; break
            k -= 1
        if open_index < 0: continue
        word_end = open_index - 1
        while word_end >= 0 and masked[word_end].isspace(): word_end -= 1
        word_start = word_end
        while word_start >= 0 and (masked[word_start].isalnum() or masked[word_start] in "_$"): word_start -= 1
        if masked[word_start + 1:word_end + 1] != "try": continue
        j = match.end()
        while j < len(masked) and masked[j].isspace(): j += 1
        if j < len(masked) and masked[j] == "(":
            depth = 0
            while j < len(masked):
                if masked[j] == "(": depth += 1
                elif masked[j] == ")":
                    depth -= 1
                    if depth == 0: j += 1; break
                j += 1
            while j < len(masked) and masked[j].isspace(): j += 1
        if j >= len(masked) or masked[j] != "{": continue
        block_open = j; depth = 0; block_close = -1
        while j < len(masked):
            if masked[j] == "{": depth += 1
            elif masked[j] == "}":
                depth -= 1
                if depth == 0: block_close = j; break
            j += 1
        if block_close < 0: continue
        body = re.sub(r"(?:\s*;)+$", "", " ".join(masked[block_open + 1:block_close].split()))
        if not body: rule = "js-empty-catch"
        elif body == "return null": rule = "js-catch-return-null"
        elif body in ("return undefined", "return"): rule = "js-catch-return-undefined"
        else: continue
        handlers.append((_line_of(line_starts, match.start()), _line_of(line_starts, block_close), rule))
    return handlers
def scan_silent_catches(
    relative: str, text: str, added_lines: set[int] | range
) -> tuple[list[dict[str, Any]], bool]:
    """Return (findings, parse_error) using post-change Python AST / JS catch context."""
    suffix = Path(relative).suffix.lower()
    if suffix not in SOURCE_EXTENSIONS or not added_lines:
        return [], False
    findings: list[dict[str, Any]] = []
    if suffix in PYTHON_EXTENSIONS:
        try:
            tree = ast.parse(text, filename=relative)
        except SyntaxError:
            return [], True
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            body = node.body
            silent_pass = bool(body) and all(isinstance(stmt, ast.Pass) for stmt in body)
            silent_return = len(body) == 1 and isinstance(body[0], ast.Return) and (
                body[0].value is None
                or (isinstance(body[0].value, ast.Constant) and body[0].value.value is None)
            )
            if not (silent_pass or silent_return):
                continue
            end = getattr(node, "end_lineno", None) or node.lineno
            hits = [line for line in added_lines if node.lineno <= line <= end]
            if hits:
                findings.append({"file": relative, "line": min(hits), "rule": "python-silent-except"})
        return findings, False
    for start, end, rule in _js_catch_handlers(_mask_js(text)):
        hits = [line for line in added_lines if start <= line <= end]
        if hits:
            findings.append({"file": relative, "line": min(hits), "rule": rule})
    return findings, False
def parse_numstat(output: str) -> list[tuple[str, int | None, int | None]]:
    entries: list[tuple[str, int | None, int | None]] = []
    for record in output.split("\0"):
        if not record:
            continue
        parts = record.split("\t", 2)
        if len(parts) != 3:
            raise _CheckError("unparseable git numstat output")
        added, deleted, path = parts
        if added == "-" or deleted == "-":
            entries.append((path, None, None))
            continue
        try:
            entries.append((path, int(added), int(deleted)))
        except ValueError as exc:
            raise _CheckError("unparseable git numstat output") from exc
    return entries
def parse_added_lines(diff_text: str) -> dict[str, set[int]]:
    added: dict[str, set[int]] = {}
    current: str | None = None
    in_hunk = False
    new_line = 0
    for raw in diff_text.splitlines():
        if raw.startswith("diff --git "):
            current, in_hunk = None, False
            continue
        if not in_hunk and raw.startswith("+++ "):
            target = raw[4:]
            if target == "/dev/null":
                current = None
            else:
                current = target[2:] if target.startswith("b/") else target
                added.setdefault(current, set())
            continue
        if not in_hunk and raw.startswith("@@") and current is not None:
            match = HUNK_HEADER.match(raw)
            if match:
                new_line, in_hunk = int(match.group(1)), True
            continue
        if not in_hunk or current is None:
            continue
        if raw.startswith("+"):
            added[current].add(new_line)
            new_line += 1
        elif raw.startswith(" "):
            new_line += 1
        elif raw.startswith("\\"):
            continue
        elif not raw.startswith("-"):
            in_hunk = False
    return added
def _git_command(repo: Path, *args: str) -> list[str]:
    return [
        "git", "--no-optional-locks", "-C", str(repo),
        "-c", "core.fsmonitor=false", "-c", "core.quotepath=false", *args,
    ]
def _run_git(repo: Path, args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            _git_command(repo, *args),
            capture_output=True, text=True, encoding="utf-8", errors="surrogateescape",
            timeout=timeout, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except FileNotFoundError as exc:
        raise _CheckError("git executable not found") from exc
    except subprocess.TimeoutExpired as exc:
        raise _CheckError(f"git command timed out: {args[0]}") from exc
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise _CheckError(f"git command could not run: {args[0]}") from exc
def _require_git(repo: Path, args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    done = _run_git(repo, args, timeout)
    if done.returncode != 0:
        raise _CheckError(f"git {args[0]} failed with exit code {done.returncode}")
    return done
def _inspect_source(
    root: Path, relative: str, added_lines: set[int] | range | None,
    report: dict[str, Any], max_file_lines: int,
) -> int | None:
    safe = _safe_path(root, relative)
    if not safe.is_file():
        return None
    info = _probe_file(safe)
    reason = info["reason"]
    skipped = report["skipped_files"]
    if reason in ("unreadable", "binary"):
        skipped[reason] += 1
        return None
    _record_oversized(report, relative, info, max_file_lines)
    if reason == "encoding":
        skipped["encoding"] += 1
        skipped["encoding_errors"] += 1
        report["encoding_errors"].append(relative)
    elif reason == "large":
        skipped["large"] += 1
    else:
        findings, parse_error = scan_silent_catches(
            relative, info["text"] or "",
            added_lines if added_lines is not None else range(1, info["lines"] + 1),
        )
        if parse_error:
            skipped["parse_error"] += 1
            report["parse_errors"].append(relative)
        report["silent_catches"].extend(findings)
    return info["lines"]
def check_repository(
    repo: Path,
    *,
    max_diff_lines: int = 400,
    max_modules: int = 3,
    max_file_lines: int = 500,
    strict: bool = False,
    git_timeout: float = GIT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    report = _empty_report(repo, strict)
    try:
        inside = _run_git(repo, ["rev-parse", "--is-inside-work-tree"], git_timeout)
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            raise _CheckError("path is not a git work tree")
        top = _require_git(repo, ["rev-parse", "--show-toplevel"], git_timeout)
        root_text = top.stdout.strip()
        if not root_text:
            raise _CheckError("cannot determine git work tree root")
        try:
            root = Path(root_text).resolve()
        except OSError as exc:
            raise _CheckError("cannot resolve git work tree root") from exc
        report["repo"] = str(root)
        head = _run_git(root, ["rev-parse", "--verify", "--quiet", "HEAD"], git_timeout)
        if head.returncode not in (0, 1):
            raise _CheckError("cannot determine HEAD state")
        has_head = head.returncode == 0
        added_map: dict[str, set[int]] = {}
        all_lines_added = not has_head
        entry_sets: list[list[tuple[str, int | None, int | None]]] = []
        def read_numstat(args: list[str]) -> None:
            done = _require_git(
                root, [*args, "--numstat", "-z", "--no-renames", "--no-ext-diff", "--no-textconv"], git_timeout
            )
            entry_sets.append(parse_numstat(done.stdout))
        if has_head:
            read_numstat(["diff", "HEAD"])
            diff = _require_git(
                root, ["diff", "HEAD", "-U0", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames"], git_timeout
            )
            added_map = parse_added_lines(diff.stdout)
        else:
            for spec in (["diff", "--cached"], ["diff"]):
                read_numstat(spec)
        untracked = _require_git(root, ["ls-files", "--others", "--exclude-standard", "-z"], git_timeout)
        report["git_available"] = True
        tracked: list[str] = []
        seen: set[str] = set()
        skipped = report["skipped_files"]
        diff_lines = 0
        modules: set[str] = set()
        for entries in entry_sets:
            for raw_path, added, deleted in entries:
                path = _normalize_changed_path(raw_path)
                if _is_skipped(path):
                    continue
                if added is None or deleted is None:
                    skipped["binary"] += 1
                    continue
                diff_lines += added + deleted
                modules.add(_module_of(path))
                if path not in seen:
                    seen.add(path)
                    _safe_path(root, path)
                    tracked.append(path)
        untracked_source: list[str] = []
        for raw_path in untracked.stdout.split("\0"):
            if not raw_path:
                continue
            path = _normalize_changed_path(raw_path)
            if _is_skipped(path) or Path(path).suffix.lower() not in SOURCE_EXTENSIONS:
                continue
            untracked_source.append(path)
        for path in tracked:
            if Path(path).suffix.lower() in SOURCE_EXTENSIONS:
                _inspect_source(
                    root, path, None if all_lines_added else added_map.get(path, set()), report, max_file_lines
                )
        for path in untracked_source:
            lines = _inspect_source(root, path, None, report, max_file_lines)
            if lines is not None:
                diff_lines += lines
                modules.add(_module_of(path))
        report["diff_lines"] = diff_lines
        report["touched_modules"] = len(modules)
        report["modules"] = sorted(modules)
        report["silent_catches"].sort(key=lambda item: (item["file"], item["line"], item["rule"]))
        report["oversized_files"].sort(key=lambda item: item["file"])
        report["encoding_errors"].sort()
        report["parse_errors"].sort()
        warnings: list[str] = []
        if diff_lines > max_diff_lines:
            warnings.append(f"diff_lines {diff_lines} exceeds max-diff-lines {max_diff_lines}")
        if len(modules) > max_modules:
            warnings.append(f"touched_modules {len(modules)} exceeds max-modules {max_modules}")
        for item in report["oversized_files"]:
            if item.get("bytes", 0) > MAX_SCAN_BYTES:
                warnings.append(f"source file {item['file']} exceeds 1 MiB scan limit ({item['bytes']} bytes)")
            if item["lines"] > max_file_lines:
                warnings.append(f"source file {item['file']} has {item['lines']} lines, exceeds max-file-lines {max_file_lines}")
        warnings.extend(f"source file {path} is not valid UTF-8" for path in report["encoding_errors"])
        warnings.extend(f"source file {path} could not be parsed as Python" for path in report["parse_errors"])
        report["warnings"] = warnings
        report["ok"] = not report["silent_catches"] and not (strict and warnings)
        return report
    except _CheckError as exc:
        report["ok"] = False
        report["error"] = str(exc)
        report["warnings"] = []
        return report
def main(argv: list[str] | None = None) -> int:
    parser = _JsonArgumentParser(prog="quality_check.py", description="Read-only quality gate for the current git changes.")
    parser.add_argument("--repo", default=".", help="repository directory to inspect (default: current directory)")
    parser.add_argument("--max-diff-lines", type=_non_negative_int, default=400, help="maximum changed lines (default: 400)")
    parser.add_argument("--max-modules", type=_non_negative_int, default=3, help="maximum touched modules (default: 3)")
    parser.add_argument("--max-file-lines", type=_non_negative_int, default=500, help="maximum lines per changed source file (default: 500)")
    parser.add_argument("--strict", action="store_true", help="exit 1 when threshold warnings exist")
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
    report = check_repository(
        repo, max_diff_lines=args.max_diff_lines, max_modules=args.max_modules,
        max_file_lines=args.max_file_lines, strict=args.strict,
    )
    _emit(report)
    if report.get("error"):
        return 2
    return 0 if report["ok"] else 1
if __name__ == "__main__":
    sys.exit(main())
