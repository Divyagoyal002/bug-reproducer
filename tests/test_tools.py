import re
import shutil

import pytest

from src.tools.repo_tools import (
    MAX_LINE_CHARS,
    MAX_MATCHES,
    SecurityError,
    read_file,
    search_code,
)


@pytest.fixture
def project(tmp_path):
    """A repo with a secret sitting just outside it."""
    (tmp_path / "secret.txt").write_text("TOP_SECRET\n")
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "core.py").write_text("import os\n\ndef find_me():\n    return 1\n")
    (root / "big.py").write_text("".join(f"value_{i} = {i}\n" for i in range(1, 2501)))
    (root / "leak.txt").symlink_to(tmp_path / "secret.txt")
    (root / "outside").symlink_to(tmp_path)
    return root


@pytest.fixture(params=["ripgrep", "python"])
def backend(request, monkeypatch):
    if request.param == "python":
        monkeypatch.setattr(shutil, "which", lambda name: None)
    elif not shutil.which("rg"):
        pytest.skip("ripgrep not installed")
    return request.param


ESCAPES = [
    "../../etc/passwd",
    "../secret.txt",
    "/etc/passwd",
    "pkg/../../secret.txt",
    "leak.txt",
    "outside/secret.txt",
    "pkg\0/core.py",
]


@pytest.mark.parametrize("path", ESCAPES)
def test_ut05_read_file_blocks_traversal(project, path):
    with pytest.raises(SecurityError):
        read_file(str(project), path)


@pytest.mark.parametrize("path", ["..", "../..", "/etc", "outside"])
def test_search_code_blocks_traversal(project, backend, path):
    with pytest.raises(SecurityError):
        search_code(str(project), "root", path)


def test_sibling_with_same_prefix_is_outside(project):
    sibling = project.parent / "repo-other"
    sibling.mkdir()
    (sibling / "x.py").write_text("x = 1\n")

    with pytest.raises(SecurityError):
        read_file(str(project), "../repo-other/x.py")


def test_search_does_not_follow_symlinks_out(project, backend):
    assert search_code(str(project), "TOP_SECRET") == []


def test_search_returns_file_line_and_content(project, backend):
    expected = [{"file": "pkg/core.py", "line": 3, "content": "def find_me():"}]

    assert search_code(str(project), r"def find_\w+") == expected
    assert search_code(str(project), "find_me", "pkg") == expected
    assert search_code(str(project), "find_me", "pkg/core.py") == expected


def test_search_is_capped_at_30(project, backend):
    matches = search_code(str(project), "value_")

    assert len(matches) == MAX_MATCHES == 30
    assert [m["line"] for m in matches] == list(range(1, 31))


def test_search_truncates_long_lines(project, backend):
    (project / "min.py").write_text("needle = '" + "a" * 200_000 + "'\n")

    (match,) = search_code(str(project), "needle")
    assert len(match["content"]) <= MAX_LINE_CHARS


def test_search_skips_hidden_and_binary_files(project, backend):
    (project / ".env").write_text("needle\n")
    (project / "blob.bin").write_bytes(b"needle\0\x01")

    assert search_code(str(project), "needle") == []


def test_search_pattern_starting_with_dash_is_not_a_flag(project, backend):
    assert search_code(str(project), "--files") == []


def test_search_rejects_invalid_regex(project, backend):
    with pytest.raises(ValueError):
        search_code(str(project), "(")


def numbered(output):
    return [line for line in output.splitlines() if re.match(r"\d+: ", line)]


@pytest.mark.parametrize("end_line", [150, 151, 2500])
def test_ec03_large_file_is_truncated(project, end_line):
    output = read_file(str(project), "big.py", 1, end_line)
    lines = numbered(output)

    assert len(lines) == 150
    assert lines[0] == "1: value_1 = 1"
    assert lines[-1] == "150: value_150 = 150"
    assert output.endswith("[more lines follow: continue with start_line=151]")


def test_read_file_defaults_and_offsets(project):
    assert len(numbered(read_file(str(project), "big.py"))) == 150
    assert read_file(str(project), "big.py", 2499, 2600) == (
        "2499: value_2499 = 2499\n2500: value_2500 = 2500"
    )
    assert read_file(str(project), "pkg/core.py", 3, 3).startswith("3: def find_me():")
    assert read_file(str(project), "big.py", 3000, 3010) == (
        "[no lines in range: file has 2500 lines]"
    )


@pytest.mark.parametrize(("start", "end"), [(0, 10), (10, 5)])
def test_read_file_rejects_bad_ranges(project, start, end):
    with pytest.raises(ValueError):
        read_file(str(project), "big.py", start, end)


def test_read_file_missing_file(project):
    with pytest.raises(FileNotFoundError):
        read_file(str(project), "nope.py")


def test_line_numbers_agree_between_tools(project, backend):
    (project / "crlf.py").write_bytes(b"a = 1\r\nb = 2\rc = 3\r\ntarget = 4\r\n")

    (match,) = search_code(str(project), "target")
    assert f"{match['line']}: target = 4" in read_file(str(project), "crlf.py")
