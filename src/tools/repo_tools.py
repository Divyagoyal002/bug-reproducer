"""Read-only tools the agent uses to explore the target repo.

Output is deliberately bounded so it fits a small local model's context window.
"""

import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

MAX_MATCHES = 30
MAX_READ_LINES = 150
MAX_LINE_CHARS = 500
_CHUNK_BYTES = 64 * 1024
_SKIP_DIRS = {"__pycache__", "node_modules", "venv"}  # fallback search only


class SecurityError(Exception):
    """A requested path resolves outside the repository."""


def _resolve_inside(repo_path: str, requested: str) -> tuple[Path, Path]:
    """Return (repo root, resolved target), following symlinks before the check."""
    root = Path(repo_path).resolve(strict=True)
    try:
        target = (root / requested).resolve()
    except (ValueError, OSError, RuntimeError) as exc:
        raise SecurityError(f"invalid path: {requested!r}") from exc
    if not target.is_relative_to(root):
        raise SecurityError(f"path escapes the repository: {requested!r}")
    return root, target


def _iter_lines(handle: BinaryIO) -> Iterator[str]:
    """Yield lines split on \\n only (matching rg), holding at most one chunk per line."""
    while chunk := handle.readline(_CHUNK_BYTES):
        head = chunk
        while chunk and not chunk.endswith(b"\n"):
            chunk = handle.readline(_CHUNK_BYTES)
        yield head.decode("utf-8", errors="replace").rstrip("\r\n")


def _is_binary(path: Path) -> bool:
    with path.open("rb") as handle:
        return b"\0" in handle.read(8192)


def search_code(repo_path: str, pattern: str, sub_path: str = ".") -> list[dict]:
    """Regex search. Returns up to 30 {"file", "line", "content"} dicts in path order.

    Hidden and binary files and symlinks found while walking are skipped. ripgrep
    also honours .gitignore; the Python fallback does not.
    """
    root, target = _resolve_inside(repo_path, sub_path)
    if not target.exists():
        raise FileNotFoundError(f"no such path in repository: {sub_path}")
    rg = shutil.which("rg")
    if rg:
        return _search_rg(rg, root, target, pattern)
    return _search_python(root, target, pattern)


def _match(file: str, line: int, content: str) -> dict:
    return {"file": file, "line": line, "content": content[:MAX_LINE_CHARS]}


def _search_rg(rg: str, root: Path, target: Path, pattern: str) -> list[dict]:
    command = [
        rg, "--no-config", "--no-messages", "--color=never", "--no-heading",
        "--line-number", "--with-filename", "--null", "--sort=path",
        f"--max-columns={MAX_LINE_CHARS}", "--max-columns-preview",
        "-e", pattern, "--", str(target.relative_to(root)),
    ]  # fmt: skip
    matches: list[dict] = []
    with subprocess.Popen(
        command, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as proc:
        for raw in proc.stdout:
            name, _, rest = raw.partition(b"\0")
            number, _, content = rest.partition(b":")
            if not number.isdigit():
                continue  # e.g. rg's "binary file matches" notice
            matches.append(
                _match(
                    name.decode("utf-8", errors="replace").removeprefix("./"),
                    int(number),
                    content.decode("utf-8", errors="replace").rstrip("\r\n"),
                )
            )
            if len(matches) == MAX_MATCHES:
                proc.kill()
                return matches
        error = proc.stderr.read().decode("utf-8", errors="replace")
    # 0 = matches, 1 = none, 2 = error (bad regex).
    if proc.returncode == 2 and not matches and error:
        raise ValueError(f"search failed: {error.strip()}")
    return matches


def _walk(path: Path) -> Iterator[Path]:
    with os.scandir(path) as scan:
        entries = sorted(scan, key=lambda entry: entry.name)
    for entry in entries:
        if entry.name.startswith(".") or entry.is_symlink():
            continue
        if entry.is_dir():
            if entry.name not in _SKIP_DIRS:
                yield from _walk(Path(entry.path))
        elif entry.is_file():
            yield Path(entry.path)


def _search_python(root: Path, target: Path, pattern: str) -> list[dict]:
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"search failed: invalid regex: {exc}") from exc

    matches: list[dict] = []
    for path in [target] if target.is_file() else _walk(target):
        try:
            if _is_binary(path):
                continue
            with path.open("rb") as handle:
                for number, line in enumerate(_iter_lines(handle), start=1):
                    if regex.search(line):
                        matches.append(_match(path.relative_to(root).as_posix(), number, line))
                        if len(matches) == MAX_MATCHES:
                            return matches
        except OSError:
            continue  # unreadable file: skip, as rg --no-messages does
    return matches


def read_file(repo_path: str, file_path: str, start_line: int = 1, end_line: int = 150) -> str:
    """Return lines start_line..end_line (inclusive) as "<number>: <text>".

    At most 150 lines are returned; a longer range is cut off with a note saying
    where to resume.
    """
    _, target = _resolve_inside(repo_path, file_path)
    if start_line < 1:
        raise ValueError("start_line must be 1 or greater")
    if end_line < start_line:
        raise ValueError(f"end_line ({end_line}) is before start_line ({start_line})")
    if not target.is_file():
        raise FileNotFoundError(f"not a file in repository: {file_path}")
    if _is_binary(target):
        raise ValueError(f"binary file: {file_path}")

    last = min(end_line, start_line + MAX_READ_LINES - 1)
    output: list[str] = []
    total = 0
    has_more = False
    with target.open("rb") as handle:
        for total, line in enumerate(_iter_lines(handle), start=1):
            if total > last:
                has_more = True
                break
            if total >= start_line:
                if len(line) > MAX_LINE_CHARS:
                    line = line[:MAX_LINE_CHARS] + " [line truncated]"
                output.append(f"{total}: {line}")

    if not output:
        return f"[no lines in range: file has {total} lines]"
    if has_more:
        output.append(f"[more lines follow: continue with start_line={last + 1}]")
    return "\n".join(output)
