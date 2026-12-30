"""Guards around a web request: input rules, one run at a time, no saved git credentials."""

import os
import threading
from pathlib import Path

from pydantic import BaseModel, Field

from src.main import run_pipeline
from src.schemas import ReproReport

# A caller must not be able to clone with the server owner's saved git credentials.
os.environ.update(
    GIT_ASKPASS="",
    GIT_CONFIG_COUNT="1",
    GIT_CONFIG_KEY_0="credential.helper",
    GIT_CONFIG_VALUE_0="",
)

# One run at a time: image builds are heavy and checkouts are shared between runs.
_running = threading.Lock()


class Busy(Exception):
    """Another reproduction is in progress."""


class ReproduceRequest(BaseModel):
    # https only: a local path would expose the server's files, and ssh would use its keys.
    repo_url: str = Field(pattern=r"^https://\S+$", max_length=500)
    commit: str | None = Field(
        default=None, pattern=r"^([A-Za-z0-9_][A-Za-z0-9._/~^-]*)?$", max_length=100
    )
    issue: str = Field(min_length=1, max_length=20_000)


class RunResponse(ReproReport):
    """The report plus the output of the last test run, for the web workbench."""

    stdout: str | None = None
    stderr: str | None = None


def run_request(request: ReproduceRequest) -> RunResponse:
    if not _running.acquire(blocking=False):
        raise Busy("Another reproduction is running. Try again when it finishes.")
    try:
        report, state = run_pipeline(request.repo_url, request.commit or None, request.issue)
    finally:
        _running.release()
    # Summary and logs can name server paths; do not reveal the account's home directory.
    home = str(Path.home())
    report.summary = report.summary.replace(home, "~")
    response = RunResponse(**report.model_dump())
    if state and (last := state.last_execution):
        response.stdout = last.stdout.replace(home, "~")
        response.stderr = last.stderr.replace(home, "~")
    return response
