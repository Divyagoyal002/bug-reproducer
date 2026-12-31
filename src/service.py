"""Guards around a web request: input rules, one run at a time, no saved git credentials."""

import json
import logging
import os
import queue
import threading
from collections.abc import Callable, Iterator
from dataclasses import asdict
from typing import Protocol

from pydantic import BaseModel, Field

from src.main import run_pipeline
from src.runlog import recording, redact
from src.schemas import ReproReport

log = logging.getLogger(__name__)

PING_SEC = 10  # keeps a proxy from closing a stream that is waiting on a slow step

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


class StepResult(BaseModel):
    name: str
    status: str  # success, warning or failure
    duration_sec: float | None
    lines: list[str]


class RunResponse(ReproReport):
    """The report plus the run's steps and the last test output, for the web workbench."""

    run_id: str = ""
    steps: list[StepResult] = Field(default_factory=list)
    stdout: str | None = None
    stderr: str | None = None


class Ledger(Protocol):
    """Keeps count and history for whoever asked for the run."""

    def start(self, request: ReproduceRequest) -> None: ...  # may refuse by raising

    def finish(self, response: RunResponse) -> None: ...


def _acquire(request: ReproduceRequest, ledger: Ledger | None) -> None:
    if not _running.acquire(blocking=False):
        log.warning("refused a run: another one is in progress")
        raise Busy("Another reproduction is running. Try again when it finishes.")
    if ledger:  # after the lock, so a refused "busy" request is not counted
        try:
            ledger.start(request)
        except BaseException:
            _running.release()
            raise


def _execute(
    request: ReproduceRequest,
    on_event: Callable[[dict], None] | None = None,
    ledger: Ledger | None = None,
) -> RunResponse:
    with recording(on_event) as run:
        report, state = run_pipeline(request.repo_url, request.commit or None, request.issue)
    # Summary and logs can name server paths and keys; neither leaves the server.
    report.summary = redact(report.summary)
    response = RunResponse(
        **report.model_dump(), run_id=run.id, steps=[asdict(s) for s in run.steps]
    )
    if state and (last := state.last_execution):
        response.stdout = redact(last.stdout)
        response.stderr = redact(last.stderr)
    if ledger:
        try:
            ledger.finish(response)
        except Exception:
            log.exception("could not save the run to history")
    return response


def run_request(request: ReproduceRequest, ledger: Ledger | None = None) -> RunResponse:
    _acquire(request, ledger)
    try:
        return _execute(request, ledger=ledger)
    finally:
        _running.release()


def stream_request(request: ReproduceRequest, ledger: Ledger | None = None) -> Iterator[str]:
    """Like run_request, but yields JSON lines while the run goes on. Raises Busy at once.

    The run has its own thread, so it finishes (and frees the lock) even if the caller leaves.
    """
    _acquire(request, ledger)
    events: queue.Queue[dict | None] = queue.Queue()

    def work() -> None:
        try:
            response = _execute(request, events.put, ledger)
            last = {"type": "result", "report": response.model_dump(mode="json")}
        except Exception:
            log.exception("the run failed")
            last = {"type": "error", "detail": "The run failed. Check the server log."}
        finally:
            _running.release()  # before the result is sent, so the caller can start again
        events.put(last)
        events.put(None)

    threading.Thread(target=work).start()
    return _json_lines(events)


def _json_lines(events: queue.Queue) -> Iterator[str]:
    while True:
        try:
            event = events.get(timeout=PING_SEC)
        except queue.Empty:
            event = {"type": "ping"}
        if event is None:
            return
        yield json.dumps(event) + "\n"
