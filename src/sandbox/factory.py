"""Pick where reproduction tests run: local Docker or E2B cloud sandboxes."""

from src.config import load_settings
from src.sandbox.e2b_runner import E2BSandbox
from src.sandbox.runner import IMAGE_TAG, DockerSandbox

BACKENDS = ("docker", "e2b")


def sandbox_backend() -> str:
    name = load_settings().sandbox_backend
    if name not in BACKENDS:
        raise ValueError(f"SANDBOX_BACKEND must be 'docker' or 'e2b', not {name!r}")
    return name


def get_sandbox(image: str = IMAGE_TAG) -> DockerSandbox | E2BSandbox:
    """`image` applies to Docker only."""
    if sandbox_backend() == "e2b":
        return E2BSandbox()
    return DockerSandbox(image=image)
