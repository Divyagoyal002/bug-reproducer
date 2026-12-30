import tempfile
from pathlib import Path

import pytest

from src.sandbox.runner import DEFAULT_WORK_DIR, DockerSandbox


@pytest.fixture
def repo():
    """A tiny target repo under $HOME, where Colima can see it (pytest's tmp_path is not)."""
    DEFAULT_WORK_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="test-repo-", dir=DEFAULT_WORK_DIR) as tmp:
        root = Path(tmp).resolve()
        (root / "calc.py").write_text("def divide(a, b):\n    return a / b\n")
        (root / "file.py").write_text("ORIGINAL = True\n")
        yield root


@pytest.fixture(scope="session")
def sandbox():
    box = DockerSandbox()
    try:
        box.client.ping()
    except Exception as exc:
        pytest.skip(f"Docker daemon unavailable (run `colima start`): {exc}")
    box.ensure_image()
    return box


@pytest.fixture(autouse=True)
def offline_sandbox_settings(monkeypatch):
    """Importing src.main loads .env; tests must not pick up a real E2B setup from it."""
    monkeypatch.delenv("SANDBOX_BACKEND", raising=False)
    monkeypatch.delenv("E2B_API_KEY", raising=False)
    monkeypatch.delenv("APP_ACCESS_TOKEN", raising=False)
