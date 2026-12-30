"""Sandbox tests. They run real containers, so a Docker daemon must be up."""

import pytest

from src.sandbox.runner import CONTAINER_LABEL, OUTPUT_LIMIT, DockerSandbox


def leftover_containers(sandbox):
    return sandbox.client.containers.list(all=True, filters={"label": CONTAINER_LABEL})


def test_ut01_real_exception_is_captured(sandbox, repo):
    result = sandbox.run_test(
        str(repo), "from calc import divide\n\ndef test_bug():\n    divide(1, 0)\n"
    )

    assert result.exit_code == 1
    assert not result.timed_out
    assert "ZeroDivisionError" in result.stdout  # pytest reports tracebacks on stdout


def test_ut02_infinite_loop_is_killed_at_30s(sandbox, repo):
    result = sandbox.run_test(str(repo), "def test_hang():\n    while True:\n        pass\n")

    assert result.timed_out
    assert result.exit_code == -1
    assert 30 <= result.duration_sec < 40
    assert "timeout" in result.stderr
    assert leftover_containers(sandbox) == []


def test_ut03_repo_is_read_only(sandbox, repo):
    result = sandbox.run_test(str(repo), "def test_write():\n    open('/workspace/file.py', 'w')\n")

    assert result.exit_code == 1
    assert "Read-only file system" in result.stdout
    assert (repo / "file.py").read_text() == "ORIGINAL = True\n"


def test_ut04_network_is_disabled(sandbox, repo):
    # A literal IP, so this cannot pass merely because DNS is unavailable.
    code = (
        "import urllib.request\n\n"
        "def test_net():\n"
        "    urllib.request.urlopen('http://1.1.1.1', timeout=20)\n"
    )
    result = sandbox.run_test(str(repo), code)

    assert result.exit_code == 1
    assert "Network is unreachable" in result.stdout
    assert result.duration_sec < 15


def test_output_is_truncated_to_the_tail(sandbox, repo):
    code = (
        "import sys\n\n"
        "def test_noisy():\n"
        "    print('HEAD-MARKER')\n"
        "    print('x' * 3_000_000)\n"
        "    print('TAIL-MARKER')\n"
        "    sys.stderr.write('e' * 10_000)\n"
        "    assert False\n"
    )
    result = sandbox.run_test(str(repo), code)

    assert len(result.stdout) == OUTPUT_LIMIT
    assert len(result.stderr) <= OUTPUT_LIMIT
    assert "HEAD-MARKER" not in result.stdout
    assert "1 failed" in result.stdout  # the end of the log is what survives


def test_passing_test_exits_zero(sandbox, repo):
    result = sandbox.run_test(
        str(repo), "from calc import divide\n\ndef test_ok():\n    assert divide(4, 2) == 2\n"
    )

    assert result.exit_code == 0
    assert not result.timed_out
    assert leftover_containers(sandbox) == []


def test_cpu_and_memory_limits_are_applied(sandbox, repo):
    code = (
        "from pathlib import Path\n\n"
        "def test_limits():\n"
        "    cgroup = Path('/sys/fs/cgroup')\n"
        "    assert (cgroup / 'cpu.max').read_text().split() == ['100000', '100000']\n"
        "    assert int((cgroup / 'memory.max').read_text()) == 512 * 1024 * 1024\n"
    )
    result = sandbox.run_test(str(repo), code)

    assert result.exit_code == 0, result.stdout


def test_memory_hog_is_stopped(sandbox, repo):
    code = "def test_oom():\n    data = bytearray(1024 * 1024 * 1024)\n    assert data\n"
    result = sandbox.run_test(str(repo), code)

    assert result.exit_code != 0
    assert not result.timed_out


def test_missing_repo_is_reported_not_raised(tmp_path):
    result = DockerSandbox().run_test(str(tmp_path / "nope"), "def test_x(): pass\n")

    assert result.exit_code == -1
    assert "not a directory" in result.stderr


@pytest.mark.parametrize("folder", [".", "tests"])
def test_repo_conftest_fixtures_are_available(sandbox, repo, folder):
    (repo / folder).mkdir(exist_ok=True)
    (repo / folder / "conftest.py").write_text(
        "import pytest\n\n@pytest.fixture\ndef answer():\n    return 42\n"
    )
    result = sandbox.run_test(str(repo), "def test_fx(answer):\n    assert answer == 42\n")

    assert result.exit_code == 0, result.stdout + result.stderr


def test_broken_conftest_is_skipped(sandbox, repo):
    (repo / "conftest.py").write_text("import not_installed_dependency\n")
    result = sandbox.run_test(str(repo), "def test_ok():\n    pass\n")

    assert result.exit_code == 0
    assert "conftest.py was skipped" in result.stderr


def test_missing_repo_image_is_not_replaced_by_the_base_image(sandbox, repo):
    box = DockerSandbox(image="repro-repo:does-not-exist")
    result = box.run_test(str(repo), "def test_ok():\n    pass\n")

    assert result.exit_code == -1
    assert "sandbox error" in result.stderr
