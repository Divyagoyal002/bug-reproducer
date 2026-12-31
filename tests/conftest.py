import os
import tempfile
from pathlib import Path

import pytest

from src.sandbox.runner import DEFAULT_WORK_DIR, DockerSandbox

# Set before test modules are imported: src.web checks MODE at import, and a developer's .env
# must not decide whether the tests can run.
os.environ["MODE"] = "LOCAL_LLM"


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
def offline_settings(monkeypatch):
    """src.config loads .env; tests must not pick up a real provider or sandbox from it."""
    for prefix in ("LLM", "OLLAMA", "GROQ", "CLAUDE"):
        for suffix in ("BASE_URL", "API_KEY", "MODEL"):
            monkeypatch.delenv(f"{prefix}_{suffix}", raising=False)
    for name in (
        "SANDBOX_BACKEND",
        "E2B_API_KEY",
        "APP_ACCESS_TOKEN",
        "ACCESS_TOKEN",
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "PUBLIC_URL",
        "RENDER_EXTERNAL_URL",
        "DATABASE_PATH",
        "DATABASE_URL",
        "DAILY_RUN_LIMIT",
    ):
        monkeypatch.delenv(name, raising=False)
    # The local mode needs no key and uses Docker, which the tests stub or skip.
    monkeypatch.setenv("MODE", "LOCAL_LLM")
