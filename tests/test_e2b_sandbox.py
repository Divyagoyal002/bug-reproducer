"""E2BSandbox and the backend factory, with the E2B SDK replaced by a fake. Runs offline."""

import io
import tarfile
from types import SimpleNamespace

import pytest
from e2b_code_interpreter import CommandExitException, TimeoutException

from src import main
from src.sandbox import e2b_runner
from src.sandbox.e2b_runner import E2BSandbox
from src.sandbox.factory import get_sandbox
from src.sandbox.runner import OUTPUT_LIMIT, DockerSandbox
from src.schemas import AgentStatus, ReportStatus

TEST_CODE = "def test_x():\n    assert False\n"


class FakeE2B:
    """Stands in for `e2b_code_interpreter.Sandbox`, class and instance at once."""

    def __init__(self):
        self.pytest_outcomes = [(0, "1 passed", "")]  # or an exception to raise
        self.install_error = None
        self.events = []
        self.written = {}
        self.commands = SimpleNamespace(run=self._run)
        self.files = SimpleNamespace(write=self.written.__setitem__)

    def create(self, **options):
        self.events.append(("create", options))
        return self

    def set_timeout(self, seconds):
        self.events.append(("set_timeout", seconds))

    def update_network(self, network):
        self.events.append(("network", network))

    def kill(self):
        self.events.append(("kill", None))

    def _run(self, command, on_stdout=None, on_stderr=None, **options):
        self.events.append(("run", command))
        if not command.startswith("python -m pytest -v"):
            if self.install_error and command.startswith("pip install --no-cache-dir"):
                raise self.install_error
            return
        outcome = self.pytest_outcomes.pop(0)
        if isinstance(outcome, Exception):
            on_stdout("collected 1 item\n")
            raise outcome
        exit_code, stdout, stderr = outcome
        on_stdout(stdout)
        on_stderr(stderr)
        if exit_code:
            raise CommandExitException(
                stderr=stderr, stdout=stdout, exit_code=exit_code, error=None
            )

    def commands_run(self):
        return [value for name, value in self.events if name == "run"]

    def names(self):
        return [name for name, _ in self.events]


@pytest.fixture
def e2b(monkeypatch):
    fake = FakeE2B()
    monkeypatch.setattr(e2b_runner, "Sandbox", fake)
    return fake


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    (path / "parser.py").write_text("x = 1\n")
    return path


def test_passing_run(e2b, repo):
    result = E2BSandbox().run_test(str(repo), TEST_CODE)

    assert (result.exit_code, result.stdout, result.timed_out) == (0, "1 passed", False)
    assert e2b.events[0] == ("create", {"timeout": 60})
    assert e2b.written["/sandbox/test_repro.py"] == TEST_CODE
    assert e2b.commands_run()[-1] == (
        "python -m pytest -v --rootdir=/workspace -p no:cacheprovider /sandbox/test_repro.py"
    )
    assert e2b.names()[-1] == "kill"


def test_failing_test_keeps_its_exit_code_and_output(e2b, repo):
    e2b.pytest_outcomes = [(1, "E   ZeroDivisionError", "warning")]

    result = E2BSandbox().run_test(str(repo), TEST_CODE)

    assert (result.exit_code, result.stderr, result.timed_out) == (1, "warning", False)
    assert "ZeroDivisionError" in result.stdout


def test_output_is_cut_to_the_last_characters(e2b, repo):
    e2b.pytest_outcomes = [(1, "a" * OUTPUT_LIMIT + "END", "b" * OUTPUT_LIMIT + "END")]

    result = E2BSandbox().run_test(str(repo), TEST_CODE)

    assert len(result.stdout) == len(result.stderr) == OUTPUT_LIMIT
    assert result.stdout.endswith("END") and result.stderr.endswith("END")


def test_timeout_keeps_partial_output_and_kills_the_sandbox(e2b, repo):
    e2b.pytest_outcomes = [TimeoutException("too slow")]

    result = E2BSandbox(timeout_sec=30).run_test(str(repo), TEST_CODE)

    assert (result.exit_code, result.timed_out) == (-1, True)
    assert result.stdout == "collected 1 item\n"
    assert "exceeding 30s" in result.stderr
    assert e2b.names()[-1] == "kill"


def test_dependencies_are_installed_online_and_the_test_runs_offline(e2b, repo):
    (repo / "requirements.txt").write_text("six\n")

    E2BSandbox().run_test(str(repo), TEST_CODE)

    commands = e2b.commands_run()
    install = commands.index("pip install --no-cache-dir -r requirements.txt")
    events = e2b.events
    offline = events.index(("network", {"allow_internet_access": False}))
    assert events.index(("run", commands[install])) < offline
    assert offline < events.index(("run", commands[-1]))
    assert ("set_timeout", 240) in events


def test_no_dependency_file_means_no_install(e2b, repo):
    E2BSandbox().run_test(str(repo), TEST_CODE)

    assert not any(c.startswith("pip install --no-cache-dir") for c in e2b.commands_run())
    assert "set_timeout" not in e2b.names()


def test_failed_install_is_a_sandbox_error(e2b, repo):
    (repo / "requirements.txt").write_text("nope\n")
    e2b.install_error = CommandExitException(
        stderr="No matching distribution", stdout="", exit_code=1, error=None
    )

    result = E2BSandbox().run_test(str(repo), TEST_CODE)

    assert (result.exit_code, result.timed_out) == (-1, False)
    assert "No matching distribution" in result.stderr
    assert e2b.names()[-1] == "kill"


def test_failure_to_create_a_sandbox_is_returned(e2b, repo):
    def refuse(**options):
        raise RuntimeError("invalid API key")

    e2b.create = refuse

    result = E2BSandbox().run_test(str(repo), TEST_CODE)

    assert (result.exit_code, result.timed_out) == (-1, False)
    assert "invalid API key" in result.stderr


def test_missing_repo_creates_no_sandbox(e2b, tmp_path):
    result = E2BSandbox().run_test(str(tmp_path / "missing"), TEST_CODE)

    assert result.exit_code == -1
    assert e2b.events == []


def test_broken_conftest_is_skipped(e2b, repo):
    (repo / "conftest.py").write_text("import missing\n")
    e2b.pytest_outcomes = [(1, "", "Error while loading plugin"), (0, "1 passed", "")]

    result = E2BSandbox().run_test(str(repo), TEST_CODE)

    assert result.exit_code == 0
    assert "conftest.py was skipped" in result.stderr
    assert " -p conftest " in e2b.commands_run()[-2]
    assert " -p conftest " not in e2b.commands_run()[-1]


def test_upload_leaves_out_secrets_and_outside_files(e2b, repo, tmp_path):
    (tmp_path / "outside.txt").write_text("server secret")
    (repo / "link.txt").symlink_to(tmp_path / "outside.txt")
    (repo / ".env").write_text("LLM_API_KEY=secret")
    (repo / ".git").mkdir()
    (repo / ".git" / "config").write_text("x")

    E2BSandbox().run_test(str(repo), TEST_CODE)

    with tarfile.open(fileobj=io.BytesIO(e2b.written["/tmp/repo.tar.gz"])) as archive:
        members = {member.name: member for member in archive.getmembers()}
    assert set(members) == {"repo", "repo/parser.py", "repo/link.txt"}
    assert members["repo/link.txt"].issym() and members["repo/link.txt"].size == 0


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, DockerSandbox), ("docker", DockerSandbox), ("e2b", E2BSandbox), ("E2B", E2BSandbox)],
)
def test_factory_follows_sandbox_backend(monkeypatch, value, expected):
    if value:
        monkeypatch.setenv("SANDBOX_BACKEND", value)

    assert type(get_sandbox()) is expected


def test_factory_rejects_an_unknown_backend(monkeypatch):
    monkeypatch.setenv("SANDBOX_BACKEND", "podman")

    with pytest.raises(ValueError, match="podman"):
        get_sandbox()


def test_pipeline_with_e2b_never_builds_a_docker_image(monkeypatch, tmp_path):
    used = []

    class FakeAgent:
        def __init__(self, llm, sandbox, repo_path, **kwargs):
            used.append(sandbox)

        def run(self, *args):
            return SimpleNamespace(
                status=AgentStatus.REPRODUCED,
                verification_reason="ok",
                current_test_code=TEST_CODE,
                matched_traceback="E",
                iteration=1,
            )

    def no_docker(*args):
        raise AssertionError("prepare_workspace builds a Docker image")

    monkeypatch.setenv("SANDBOX_BACKEND", "e2b")
    monkeypatch.setattr(main, "prepare_workspace", no_docker)
    monkeypatch.setattr(main, "checkout", lambda repo, commit: (tmp_path, "abc"))
    monkeypatch.setattr(main, "ReproAgent", FakeAgent)
    monkeypatch.setattr(main, "create_llm", lambda: None)

    report, _ = main.run_pipeline("https://example.com/r", None, "issue")

    assert report.status == ReportStatus.REPRODUCED
    assert type(used[0]) is E2BSandbox
