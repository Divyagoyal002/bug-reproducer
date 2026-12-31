"""Turn a repo URL or local path into a checkout plus a Docker image with its dependencies."""

import hashlib
import io
import logging
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

from docker.errors import BuildError, DockerException, ImageNotFound
from requests.exceptions import RequestException

from src.config import load_settings
from src.runlog import step
from src.sandbox.runner import APP_DIR, DOCKERFILE, IMAGE_TAG, DockerSandbox

WORKSPACES_DIR = APP_DIR / "workspaces"
REPO_IMAGE = "repro-repo"
INPUTS_LABEL = "bug-reproducer.inputs"
SHORT_SHA = 12
_MANIFESTS = ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt")
_SKIP_ANYWHERE = {".git", "__pycache__", "node_modules", ".tox"}
_SKIP_AT_ROOT = {".venv", "venv"}

log = logging.getLogger(__name__)


class WorkspaceError(Exception):
    """The repo could not be checked out or its image could not be built."""


@dataclass(frozen=True)
class Workspace:
    path: Path
    short_sha: str
    image: str


def _git(*args: str, cwd: Path | None = None) -> str:
    env = os.environ | {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "file:git:http:https:ssh",  # no ext:: command execution
    }
    try:
        done = subprocess.run(
            ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=600
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorkspaceError(f"git {args[0]} failed: {exc}") from exc
    if done.returncode != 0:
        raise WorkspaceError(f"git {args[0]} failed: {done.stderr.strip()[-1000:]}")
    return done.stdout.strip()


def _repo_name(source: str) -> str:
    last = re.split(r"[/:]", source.rstrip("/"))[-1].removesuffix(".git")
    return re.sub(r"[^A-Za-z0-9._-]", "-", last) or "repo"


def _resolve_commit(repo: Path, commit: str) -> str:
    if commit.startswith("-"):
        raise WorkspaceError(f"invalid commit: {commit!r}")
    for ref in (commit, f"origin/{commit}"):
        try:
            return _git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}", cwd=repo)
        except WorkspaceError:
            continue
    # Not reachable from any branch or tag (e.g. a pull request head): ask for it by name.
    _git("fetch", "--quiet", "origin", commit, cwd=repo)
    return _git("rev-parse", "--verify", "FETCH_HEAD^{commit}", cwd=repo)


def _clone(source: str, commit: str | None, root: Path) -> tuple[Path, str]:
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="clone-", dir=root, ignore_cleanup_errors=True) as tmp:
        checkout = Path(tmp) / "repo"
        _git("clone", "--quiet", "--no-checkout", "--", source, str(checkout))
        sha = _resolve_commit(checkout, commit or "HEAD")
        _git("checkout", "--quiet", "--detach", sha, cwd=checkout)
        destination = root / f"{_repo_name(source)}_{sha[:SHORT_SHA]}"
        if not destination.exists():
            checkout.rename(destination)
        elif _git("rev-parse", "HEAD", cwd=destination) != sha:
            raise WorkspaceError(f"{destination} holds a different commit; delete it and retry")
    return destination, sha[:SHORT_SHA]


def checkout(repo: str, commit: str | None = None, root: Path = WORKSPACES_DIR) -> tuple[Path, str]:
    """Return (directory, short sha).

    A local directory without `commit` is used in place. Anything else is cloned
    into `root`, so the caller's own checkout is never modified.
    """
    local = Path(repo).expanduser()
    if local.is_dir():
        local = local.resolve()
        if commit:
            return _clone(str(local), commit, root)
        mounted = load_settings().sandbox_backend == "docker"  # E2B uploads a copy instead
        if mounted and sys.platform == "darwin" and not local.is_relative_to(Path.home().resolve()):
            raise WorkspaceError(f"Colima can only mount paths under your home folder: {local}")
        if (local / ".git").exists():
            return local, _git("rev-parse", "HEAD", cwd=local)[:SHORT_SHA]
        return local, hashlib.sha256(str(local).encode()).hexdigest()[:SHORT_SHA]
    return _clone(repo, commit, root)


def _is_installable(repo: Path) -> bool:
    if (repo / "setup.py").is_file() or (repo / "setup.cfg").is_file():
        return True
    try:
        config = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    # A pyproject.toml holding only tool settings has nothing to install.
    return bool({"project", "build-system"} & config.keys() or "poetry" in config.get("tool", {}))


def install_command(repo: Path) -> str | None:
    """The shell command that installs this repo's dependencies, or None if it has none."""
    requirements = (repo / "requirements.txt").is_file()
    pip = "pip install --no-cache-dir"
    if _is_installable(repo):
        # pip ignores extras a project does not define.
        command = f'{pip} -e ".[test,tests,testing]"'
        if requirements:
            command = f"{command} || {pip} -r requirements.txt"
    elif requirements:
        command = f"{pip} -r requirements.txt"
    else:
        return None
    return command


def dockerfile_for(repo: Path) -> str | None:
    """The Dockerfile for this repo's image, or None if it declares no dependencies."""
    command = install_command(repo)
    if command is None:
        return None
    return (
        f"FROM {IMAGE_TAG}\n"
        # .git is left out of the build, so VCS-based versioning needs to be told.
        "ARG SETUPTOOLS_SCM_PRETEND_VERSION=999.0.0\n"
        "COPY repo/ /workspace/\n"
        f"RUN {command}\n"
    )


def _inputs_hash(repo: Path, dockerfile: str) -> str:
    digest = hashlib.sha256(dockerfile.encode() + DOCKERFILE.read_bytes())
    for name in _MANIFESTS:
        if (repo / name).is_file():
            digest.update(name.encode() + (repo / name).read_bytes())
    return digest.hexdigest()


def keep_file(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
    parts = Path(member.name).parts[1:]  # drop the leading "repo"
    if not parts:
        return member
    if _SKIP_ANYWHERE.intersection(parts) or parts[0] in _SKIP_AT_ROOT:
        return None
    if parts[-1] == ".env" or parts[-1].startswith(".env."):
        return None  # secrets must not be baked into an image
    return member


def build_image(sandbox: DockerSandbox, repo: Path, short_sha: str) -> str:
    """Build (or reuse) `repro-repo:<short_sha>`. Network is on for this step only."""
    dockerfile = dockerfile_for(repo)
    try:
        sandbox.ensure_image()
        if dockerfile is None:
            return IMAGE_TAG
        tag = f"{REPO_IMAGE}:{short_sha}"
        inputs = _inputs_hash(repo, dockerfile)
        try:
            if sandbox.client.images.get(tag).labels.get(INPUTS_LABEL) == inputs:
                return tag
        except ImageNotFound:
            pass

        with tempfile.TemporaryFile() as context:  # on disk, not in RAM
            with tarfile.open(fileobj=context, mode="w") as archive:
                info = tarfile.TarInfo("Dockerfile")
                info.size = len(dockerfile.encode())
                archive.addfile(info, io.BytesIO(dockerfile.encode()))
                archive.add(repo, arcname="repo", filter=keep_file)
            context.seek(0)
            sandbox.build(
                fileobj=context,
                custom_context=True,
                tag=tag,
                labels={INPUTS_LABEL: inputs},
                rm=True,
                forcerm=True,
            )
        return tag
    except BuildError as exc:
        log = "".join(chunk.get("stream", "") for chunk in exc.build_log)
        raise WorkspaceError(f"image build failed: {exc.msg}\n{log[-2000:]}") from exc
    except (DockerException, RequestException, OSError) as exc:
        raise WorkspaceError(f"image build failed: {exc}") from exc


def prepare_workspace(
    repo: str,
    commit: str | None = None,
    root: Path = WORKSPACES_DIR,
    sandbox: DockerSandbox | None = None,
) -> Workspace:
    with step("Check out repository"):
        path, short_sha = checkout(repo, commit, root)
        log.info("checked out %s at %s", short_sha, path)
    with step("Build sandbox image"):
        image = build_image(sandbox or DockerSandbox(), path, short_sha)
        log.info("using image %s", image)
    return Workspace(path=path, short_sha=short_sha, image=image)
