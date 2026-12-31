"""Run one reproduction test inside a locked-down, throwaway Docker container."""

import logging
import os
import tempfile
import time
from pathlib import Path

import docker
from docker.credentials.errors import StoreError
from docker.errors import DockerException, ImageNotFound
from docker.types import LogConfig, Mount
from requests.exceptions import RequestException

from src.schemas import ExecutionResult

IMAGE_TAG = "bug-reproducer-sandbox:latest"
DOCKERFILE = Path(__file__).resolve().parents[2] / "Dockerfile.sandbox"
OUTPUT_LIMIT = 4000
TEST_FILENAME = "test_repro.py"
CONTAINER_LABEL = "bug-reproducer.sandbox"

# Colima only shares $HOME with its VM by default, so the macOS temp dir
# (/var/folders/...) cannot be bind-mounted. Keep everything under $HOME.
APP_DIR = Path.home() / ".bug-reproducer"
DEFAULT_WORK_DIR = APP_DIR / "tmp"
# pytest only discovers conftest.py next to or above the test file, and the test lives
# in /sandbox. These are loaded as plugins so the repo's fixtures are available.
CONFTEST_PATHS = ("conftest.py", "tests/conftest.py", "test/conftest.py")
PLUGIN_LOAD_ERROR = "Error while loading plugin"

log = logging.getLogger(__name__)


def _tail(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")[-OUTPUT_LIMIT:]


def _connect() -> docker.DockerClient:
    """Connect to the daemon the `docker` CLI would use.

    `docker.from_env()` ignores CLI contexts, and Colima is selected through one.
    """
    if os.environ.get("DOCKER_HOST"):
        return docker.from_env()
    context = docker.ContextAPI.get_current_context()
    if context is None or context.name == "default":
        return docker.from_env()
    return docker.DockerClient(base_url=context.Host)


class DockerSandbox:
    def __init__(
        self,
        timeout_sec: float = 30,
        image: str = IMAGE_TAG,
        work_dir: str | Path = DEFAULT_WORK_DIR,
    ) -> None:
        self.timeout_sec = timeout_sec
        self.image = image
        self.work_dir = Path(work_dir)
        self._client: docker.DockerClient | None = None

    @property
    def client(self) -> docker.DockerClient:
        if self._client is None:
            self._client = _connect()
        return self._client

    def ensure_image(self) -> None:
        """Build the sandbox image if it is missing. Needs network the first time."""
        try:
            self.client.images.get(self.image)
        except ImageNotFound:
            if self.image != IMAGE_TAG:
                raise  # a repo image is built by src.sandbox.workspace, never from here
            # Passing the Dockerfile alone avoids sending the project as build context.
            with DOCKERFILE.open("rb") as dockerfile:
                self.build(fileobj=dockerfile, tag=self.image, rm=True)

    def build(self, **kwargs) -> None:
        """`images.build` that survives a broken credential helper.

        A config left behind by Docker Desktop names a helper that no longer works. Only
        public images are pulled here, so retry without sending any credentials.
        """
        try:
            self.client.images.build(**kwargs)
        except StoreError:
            self.client.api._set_auth_headers = lambda headers: None
            kwargs["fileobj"].seek(0)
            self.client.images.build(**kwargs)

    def run_test(self, repo_path: str, test_code: str) -> ExecutionResult:
        """Run `test_code` with pytest against the repo mounted read-only at /workspace.

        Sandbox failures (bad path, daemon down) are returned as exit_code -1, not raised.
        """
        started = time.monotonic()
        repo = Path(repo_path).resolve()
        if not repo.is_dir():
            return self._error(f"repo_path is not a directory: {repo_path}", started)

        try:
            self.ensure_image()
            self.work_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(
                prefix="sandbox-", dir=self.work_dir, ignore_cleanup_errors=True
            ) as scratch:
                Path(scratch, TEST_FILENAME).write_text(test_code, encoding="utf-8")
                return self._run_with_conftests(repo, Path(scratch).resolve())
        except (DockerException, RequestException, OSError) as exc:
            return self._error(f"sandbox error: {exc}", started)

    def _run_with_conftests(self, repo: Path, scratch: Path) -> ExecutionResult:
        plugins = [
            path.removesuffix(".py").replace("/", ".")
            for path in CONFTEST_PATHS
            if (repo / path).is_file()
        ]
        result = self._run_container(repo, scratch, plugins)
        if plugins and PLUGIN_LOAD_ERROR in result.stdout + result.stderr:
            # A conftest that cannot be imported would fail every test; run without it.
            reason = result.stderr[-1000:]
            result = self._run_container(repo, scratch, [])
            note = f"\nsandbox: repo conftest.py was skipped, it failed to load:\n{reason}"
            result.stderr = (result.stderr + note)[-OUTPUT_LIMIT:]
        return result

    def _run_container(self, repo: Path, scratch: Path, plugins: list[str]) -> ExecutionResult:
        command = ["python", "-m", "pytest", f"/sandbox/{TEST_FILENAME}"]
        command += ["--rootdir=/workspace", "-p", "no:cacheprovider"]
        for plugin in plugins:
            command += ["-p", plugin]
        container = self.client.containers.create(
            self.image,
            command=command,
            # The Mount API fails loudly on a source the VM cannot see; `-v` would
            # silently mount an empty directory instead.
            mounts=[
                Mount("/workspace", str(repo), type="bind", read_only=True),
                Mount("/sandbox", str(scratch), type="bind", read_only=False),
            ],
            working_dir="/workspace",
            labels={CONTAINER_LABEL: "1"},
            environment={"PYTHONPATH": "/workspace:/workspace/src", "HOME": "/tmp"},
            user=f"{os.getuid()}:{os.getgid()}",
            network_disabled=True,
            mem_limit="512m",
            memswap_limit="512m",
            nano_cpus=1_000_000_000,
            pids_limit=128,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges"],
            # Bounds disk use and the memory needed to read logs back.
            log_config=LogConfig(type="json-file", config={"max-size": "1m", "max-file": "2"}),
        )
        try:
            started = time.monotonic()
            log.info("running pytest in an offline container (%s)", self.image)
            container.start()
            timed_out = self._wait(container, started + self.timeout_sec)
            duration = time.monotonic() - started

            stdout = _tail(container.logs(stdout=True, stderr=False))
            stderr = _tail(container.logs(stdout=False, stderr=True))
            if timed_out:
                exit_code = -1
                note = f"\nsandbox: killed after exceeding {self.timeout_sec}s timeout"
                stderr = (stderr + note)[-OUTPUT_LIMIT:]
            else:
                state = container.attrs["State"]
                exit_code = state["ExitCode"]
                if state.get("OOMKilled"):
                    note = "\nsandbox: killed for exceeding the 512m memory limit"
                    stderr = (stderr + note)[-OUTPUT_LIMIT:]

            return ExecutionResult(
                exit_code=exit_code,
                stdout=stdout,
                stderr=stderr,
                timed_out=timed_out,
                duration_sec=duration,
            )
        finally:
            container.remove(force=True)

    @staticmethod
    def _wait(container, deadline: float) -> bool:
        """Block until the container exits or the deadline passes. True means killed."""
        while True:
            container.reload()
            if container.status == "exited":
                return False
            if time.monotonic() >= deadline:
                container.kill()
                return True
            time.sleep(0.1)

    @staticmethod
    def _error(message: str, started: float) -> ExecutionResult:
        return ExecutionResult(
            exit_code=-1,
            stdout="",
            stderr=message[-OUTPUT_LIMIT:],
            timed_out=False,
            duration_sec=time.monotonic() - started,
        )
