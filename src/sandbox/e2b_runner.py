"""Run one reproduction test in a throwaway E2B cloud sandbox. Same contract as DockerSandbox."""

import logging
import tarfile
import tempfile
import time
from pathlib import Path

from e2b_code_interpreter import CommandExitException, Sandbox, TimeoutException

from src.sandbox.runner import CONFTEST_PATHS, OUTPUT_LIMIT, PLUGIN_LOAD_ERROR, TEST_FILENAME
from src.sandbox.workspace import install_command, keep_file
from src.schemas import ExecutionResult

SANDBOX_LIFETIME_SEC = 60
INSTALL_TIMEOUT_SEC = 180
WORKSPACE_DIR = "/workspace"
TEST_DIR = "/sandbox"
ARCHIVE = "/tmp/repo.tar.gz"

log = logging.getLogger(__name__)


class E2BSandbox:
    def __init__(self, timeout_sec: float = 30) -> None:
        self.timeout_sec = timeout_sec

    def run_test(self, repo_path: str, test_code: str) -> ExecutionResult:
        """Run `test_code` with pytest against a copy of the repo at /workspace.

        Sandbox failures (no key, API down, install error) are returned as exit_code -1.
        """
        started = time.monotonic()
        repo = Path(repo_path).resolve()
        if not repo.is_dir():
            return _result(-1, "", f"repo_path is not a directory: {repo_path}", started)

        sandbox = None
        try:
            log.info("creating an E2B sandbox")
            sandbox = Sandbox.create(timeout=SANDBOX_LIFETIME_SEC)
            log.info("uploading the repository")
            _upload(sandbox, repo, test_code)
            self._install(sandbox, repo)
            # Only installation needs the network; the test runs without it.
            sandbox.update_network({"allow_internet_access": False})
            log.info("internet access off, running pytest")
            return self._run_with_conftests(sandbox, repo)
        except CommandExitException as exc:  # a setup step; test failures are caught in _pytest
            output = f"{exc.stdout}\n{exc.stderr}"[-OUTPUT_LIMIT:]
            return _result(-1, "", f"sandbox setup failed:\n{output}", started)
        except Exception as exc:  # the SDK raises its own errors and HTTP client errors
            return _result(-1, "", f"sandbox error: {type(exc).__name__}: {exc}", started)
        finally:
            if sandbox is not None:
                # A failed kill must not hide the result; the sandbox expires by itself.
                try:
                    sandbox.kill()
                except Exception as exc:
                    log.warning("could not stop the E2B sandbox, it will expire: %s", exc)

    def _install(self, sandbox, repo: Path) -> None:
        sandbox.commands.run("python -m pytest --version || pip install pytest", user="root")
        if command := install_command(repo):
            log.info("installing dependencies")
            # Installing can outlast the initial lifetime.
            sandbox.set_timeout(INSTALL_TIMEOUT_SEC + SANDBOX_LIFETIME_SEC)
            sandbox.commands.run(
                command,
                cwd=WORKSPACE_DIR,
                user="root",
                # .git is not uploaded, so VCS-based versioning needs to be told.
                envs={"SETUPTOOLS_SCM_PRETEND_VERSION": "999.0.0"},
                timeout=INSTALL_TIMEOUT_SEC,
            )

    def _run_with_conftests(self, sandbox, repo: Path) -> ExecutionResult:
        plugins = [
            path.removesuffix(".py").replace("/", ".")
            for path in CONFTEST_PATHS
            if (repo / path).is_file()
        ]
        result = self._pytest(sandbox, plugins)
        if plugins and PLUGIN_LOAD_ERROR in result.stdout + result.stderr:
            # A conftest that cannot be imported would fail every test; run without it.
            reason = result.stderr[-1000:]
            result = self._pytest(sandbox, [])
            note = f"\nsandbox: repo conftest.py was skipped, it failed to load:\n{reason}"
            result.stderr = (result.stderr + note)[-OUTPUT_LIMIT:]
        return result

    def _pytest(self, sandbox, plugins: list[str]) -> ExecutionResult:
        command = f"python -m pytest -v --rootdir={WORKSPACE_DIR} -p no:cacheprovider"
        command += "".join(f" -p {plugin}" for plugin in plugins)
        command += f" {TEST_DIR}/{TEST_FILENAME}"
        stdout: list[str] = []  # collected as they arrive, to survive a timeout
        stderr: list[str] = []
        started = time.monotonic()
        try:
            sandbox.commands.run(
                command,
                cwd=WORKSPACE_DIR,
                envs={"PYTHONPATH": f"{WORKSPACE_DIR}:{WORKSPACE_DIR}/src", "HOME": "/tmp"},
                timeout=self.timeout_sec,
                on_stdout=stdout.append,
                on_stderr=stderr.append,
            )
            exit_code = 0
        except CommandExitException as exc:
            exit_code = exc.exit_code
        except TimeoutException:
            stderr.append(f"\nsandbox: killed after exceeding {self.timeout_sec}s timeout")
            return _result(-1, "".join(stdout), "".join(stderr), started, timed_out=True)
        return _result(exit_code, "".join(stdout), "".join(stderr), started)


def _upload(sandbox, repo: Path, test_code: str) -> None:
    """Copy the repo to /workspace and the test to /sandbox."""
    with tempfile.TemporaryFile() as archive:
        # Symlinks are stored as links, so one pointing outside the repo uploads nothing.
        with tarfile.open(fileobj=archive, mode="w:gz") as tar:
            tar.add(repo, arcname="repo", filter=keep_file)
        archive.seek(0)
        sandbox.files.write(ARCHIVE, archive.read())
    sandbox.commands.run(
        f"mkdir -p {WORKSPACE_DIR} {TEST_DIR} && chmod 777 {TEST_DIR} && "
        f"tar -xzf {ARCHIVE} -C {WORKSPACE_DIR} --strip-components=1 --no-same-owner",
        user="root",
    )
    sandbox.files.write(f"{TEST_DIR}/{TEST_FILENAME}", test_code)


def _result(
    exit_code: int, stdout: str, stderr: str, started: float, timed_out: bool = False
) -> ExecutionResult:
    return ExecutionResult(
        exit_code=exit_code,
        stdout=stdout[-OUTPUT_LIMIT:],
        stderr=stderr[-OUTPUT_LIMIT:],
        timed_out=timed_out,
        duration_sec=time.monotonic() - started,
    )
