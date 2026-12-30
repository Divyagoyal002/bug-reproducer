"""Checkout and repo-image tests. The image tests install from PyPI, so they need network."""

import subprocess
import tempfile
import uuid
from pathlib import Path

import pytest

from src.sandbox.runner import DEFAULT_WORK_DIR, IMAGE_TAG, DockerSandbox
from src.sandbox.workspace import (
    WorkspaceError,
    build_image,
    checkout,
    dockerfile_for,
    prepare_workspace,
)


def git(repo, *args):
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    done = subprocess.run(
        ["git", *identity, *args], cwd=repo, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


@pytest.fixture
def origin(repo):
    """A git repo with two commits."""
    git(repo, "init", "--quiet")
    git(repo, "add", "-A")
    git(repo, "commit", "--quiet", "-m", "one")
    first = git(repo, "rev-parse", "HEAD")
    (repo / "calc.py").write_text("CHANGED = True\n")
    git(repo, "commit", "--quiet", "-am", "two")
    return repo, first


@pytest.fixture
def root():
    DEFAULT_WORK_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="workspaces-", dir=DEFAULT_WORK_DIR) as tmp:
        yield Path(tmp)


def test_clone_at_commit_leaves_the_source_alone(origin, root):
    repo, first = origin

    path, short_sha = checkout(str(repo), first, root)

    assert short_sha == first[:12]
    assert path == root / f"{repo.name}_{first[:12]}"
    assert "def divide" in (path / "calc.py").read_text()
    assert (repo / "calc.py").read_text() == "CHANGED = True\n"
    assert checkout(str(repo), first, root) == (path, short_sha)  # reused


def test_clone_from_url_uses_head(origin, root):
    repo, _ = origin

    path, short_sha = checkout(repo.as_uri(), None, root)

    assert short_sha == git(repo, "rev-parse", "HEAD")[:12]
    assert path.parent == root


def test_local_path_without_commit_is_used_in_place(origin, root):
    repo, _ = origin

    assert checkout(str(repo), None, root)[0] == repo


@pytest.mark.parametrize("commit", ["--upload-pack=x", "0" * 40])
def test_bad_commit_is_rejected(origin, root, commit):
    with pytest.raises(WorkspaceError):
        checkout(str(origin[0]), commit, root)


def test_ext_protocol_cannot_run_commands(root, tmp_path):
    marker = tmp_path / "pwned"

    with pytest.raises(WorkspaceError):
        checkout(f"ext::sh -c touch% {marker}", None, root)
    assert not marker.exists()


def test_dockerfile_depends_on_declared_dependencies(tmp_path):
    assert dockerfile_for(tmp_path) is None
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n")
    assert dockerfile_for(tmp_path) is None
    (tmp_path / "requirements.txt").write_text("six\n")
    assert "pip install --no-cache-dir -r requirements.txt" in dockerfile_for(tmp_path)
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "1"\n')
    assert '-e ".[test,tests,testing]" || ' in dockerfile_for(tmp_path)


def test_repo_without_dependencies_uses_the_base_image(sandbox, repo, root):
    assert prepare_workspace(str(repo), root=root, sandbox=sandbox).image == IMAGE_TAG


@pytest.mark.parametrize("manifest", ["pyproject", "requirements"])
def test_dependencies_are_installed_and_usable_offline(sandbox, repo, manifest):
    if manifest == "pyproject":
        (repo / "pyproject.toml").write_text(
            '[build-system]\nrequires = ["setuptools>=68"]\n'
            'build-backend = "setuptools.build_meta"\n'
            '[project]\nname = "demo"\nversion = "1"\ndependencies = ["six"]\n'
            '[tool.setuptools]\npy-modules = ["calc"]\n'
        )
    else:
        (repo / "requirements.txt").write_text("six\n")
    (repo / ".env").write_text("SECRET=1\n")
    short_sha = f"test-{uuid.uuid4().hex[:8]}"

    tag = build_image(sandbox, repo, short_sha)
    try:
        assert tag == f"repro-repo:{short_sha}"
        image_id = sandbox.client.images.get(tag).id
        assert build_image(sandbox, repo, short_sha) == tag
        assert sandbox.client.images.get(tag).id == image_id  # cached

        code = "import six\nfrom calc import divide\n\ndef test_dep():\n    assert divide(4, 2)\n"
        result = DockerSandbox(image=tag).run_test(str(repo), code)
        assert result.exit_code == 0, result.stdout

        baked = sandbox.client.containers.run(
            tag, ["ls", "-A", "/workspace"], remove=True, network_disabled=True
        )
        assert b".env" not in baked
    finally:
        sandbox.client.images.remove(tag, force=True)


def test_failed_install_is_reported(sandbox, repo):
    (repo / "requirements.txt").write_text("./does-not-exist\n")

    with pytest.raises(WorkspaceError, match="image build failed"):
        build_image(sandbox, repo, f"test-{uuid.uuid4().hex[:8]}")
