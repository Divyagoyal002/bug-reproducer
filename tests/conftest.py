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
