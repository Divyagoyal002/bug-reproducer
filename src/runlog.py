"""Logging for runs: console output with a run ID, and named steps the web page can show.

Everything logged under `src.` while a step is open is also kept in that step. INFO and above
go to the console; DEBUG lines (test code, pytest output) are kept in the step only.
"""

import logging
import os
import re
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from pathlib import Path

MAX_STEP_LINES = 400
MAX_LINE_CHARS = 500
_FORMAT = "%(asctime)s %(levelname)s [%(run_id)s] %(name)s: %(message)s"
_SECRET_NAME = re.compile(r"(_API_KEY|_TOKEN|_SECRET)$")
_URL_CREDENTIALS = re.compile(r"(?<=://)[^/@\s]+@")

log = logging.getLogger(__name__)


def redact(text: str) -> str:
    """Remove keys, tokens, URL credentials and the home path before text is shown anywhere."""
    for name, value in os.environ.items():
        value = value.strip()
        if len(value) >= 8 and _SECRET_NAME.search(name):
            text = text.replace(value, "***")
    return _URL_CREDENTIALS.sub("***@", text).replace(str(Path.home()), "~")


@dataclass
class Step:
    name: str
    status: str = "running"  # then success, warning or failure
    duration_sec: float | None = None
    lines: list[str] = field(default_factory=list)


class Run:
    """The steps of one run. `on_event` receives each change as it happens."""

    def __init__(self, on_event: Callable[[dict], None] | None = None) -> None:
        self.id = uuid.uuid4().hex[:8]
        self.steps: list[Step] = []
        self.current: Step | None = None
        self.on_event = on_event

    def emit_step(self) -> None:
        if self.on_event and self.current:
            step = asdict(self.current) | {"lines": []}  # lines are sent one at a time
            self.on_event({"type": "step", "index": len(self.steps) - 1, "step": step})

    def add_line(self, line: str) -> None:
        if self.current is None:
            return
        count = len(self.current.lines)
        if count > MAX_STEP_LINES:
            return
        line = "[more lines were cut]" if count == MAX_STEP_LINES else line[:MAX_LINE_CHARS]
        self.current.lines.append(line)
        if self.on_event:
            self.on_event({"type": "log", "index": len(self.steps) - 1, "line": line})


_run: ContextVar[Run | None] = ContextVar("run", default=None)


def current_run_id() -> str:
    run = _run.get()
    return run.id if run else "-"


@contextmanager
def recording(on_event: Callable[[dict], None] | None = None) -> Iterator[Run]:
    run = Run(on_event)
    token = _run.set(run)
    try:
        yield run
    finally:
        _run.reset(token)


def mark(status: str) -> None:
    """Set how the open step ended: "warning" or "failure". A failure is not downgraded."""
    run = _run.get()
    if run and run.current and run.current.status != "failure":
        run.current.status = status


@contextmanager
def step(name: str) -> Iterator[None]:
    """A named part of a run. An exception inside marks it failed and passes through."""
    run = _run.get()
    current = Step(name)
    started = time.monotonic()
    if run:
        run.steps.append(current)
        run.current = current
        run.emit_step()
    log.info("step started: %s", name)
    try:
        yield
    except Exception as exc:
        current.status = "failure"
        log.error("%s: %s", type(exc).__name__, exc)
        raise
    finally:
        if current.status == "running":
            current.status = "success"
        current.duration_sec = round(time.monotonic() - started, 2)
        log.info("step %s: %s (%.2fs)", current.status, name, current.duration_sec)
        if run:
            run.emit_step()
            run.current = None


class _StepHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        run = _run.get()
        # This module's own start and end lines are already shown as the step itself.
        if run is None or record.name == __name__:
            return
        prefix = "" if record.levelno <= logging.INFO else f"{record.levelname}: "
        try:
            for line in redact(prefix + record.getMessage()).splitlines():
                run.add_line(line)
        except Exception:
            self.handleError(record)


class _ConsoleFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        record.run_id = current_run_id()
        return redact(super().format(record))  # includes any traceback


class _ConsoleHandler(logging.StreamHandler):
    """A distinct type, so setup_logging can tell that it already ran."""


_source = logging.getLogger("src")
_source.setLevel(logging.DEBUG)
_source.addHandler(_StepHandler())


def setup_logging() -> None:
    """Send this project's logs to stderr. Safe to call more than once."""
    if any(isinstance(handler, _ConsoleHandler) for handler in _source.handlers):
        return
    console = _ConsoleHandler()
    console.setLevel(logging.INFO)
    console.setFormatter(_ConsoleFormatter(_FORMAT))
    _source.addHandler(console)
