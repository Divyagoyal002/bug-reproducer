"""Decide whether a test run really reproduces the issue: rules first, then the model."""

import re
from dataclasses import dataclass

from pydantic import BaseModel

from src.agent import prompts
from src.agent.llm import LLM
from src.schemas import ExecutionResult

TRACEBACK_CHARS = 2000

_EXIT_REASONS = {
    0: "The test passed, so the bug was not triggered. Assert the correct behaviour so that "
    "the test fails while the bug is present.",
    2: "pytest could not collect the test (syntax or import error). Fix the test.",
    3: "pytest hit an internal or plugin error. Simplify the test.",
    4: "pytest usage or conftest error; no test ran.",
    5: "pytest found no tests. Define a function named test_*.",
}
_IMPORT_ERRORS = ("ImportError", "ModuleNotFoundError")
_OWN_ERRORS = ("NameError", "UnboundLocalError", "SyntaxError", "IndentationError", *_IMPORT_ERRORS)
# pytest ends each traceback with "<file>:<line>: <ExceptionName>".
_CRASH_LINE = re.compile(r"^(\S+\.py):\d+: ([A-Za-z_][\w.]*)$", re.MULTILINE)


class Verdict(BaseModel):
    reason: str
    matches_issue: bool


@dataclass
class Verification:
    reproduced: bool
    reason: str
    matched_traceback: str | None = None


def gate(issue: str, result: ExecutionResult) -> str | None:
    """Deterministic rejection. Returns the reason, or None if the model should judge."""
    if result.timed_out:
        return "The test timed out. Avoid loops, waiting and network calls."
    if result.exit_code == -1:
        return f"The sandbox failed: {result.stderr[-300:]}"
    if result.exit_code in _EXIT_REASONS:
        return _EXIT_REASONS[result.exit_code]

    output = f"{result.stdout}\n{result.stderr}"
    if missing := re.search(r"fixture '(\w+)' not found", output):
        return f"The test uses a fixture that does not exist: {missing[1]}."
    crashes = _CRASH_LINE.findall(result.stdout)
    own = [
        error
        for file, error in crashes
        if file.endswith("sandbox/test_repro.py")
        and error in _OWN_ERRORS
        # An issue about an import failure may legitimately surface on the test's import.
        and not (error in _IMPORT_ERRORS and error in issue)
    ]
    if crashes and len(own) == len(crashes):
        return f"{own[0]} raised by the test file itself, not by the repository. Fix the test."
    return None


def extract_traceback(result: ExecutionResult) -> str:
    start = result.stdout.find("= FAILURES =")
    if start == -1:
        text = f"{result.stdout}\n{result.stderr}".strip()
    else:
        text = result.stdout[result.stdout.rfind("\n", 0, start) + 1 :].strip()
    return text[-TRACEBACK_CHARS:]


def verify(
    llm: LLM,
    issue: str,
    test_code: str,
    result: ExecutionResult,
    timeout: float | None = None,
) -> Verification:
    """Raises LLMError if the model endpoint fails."""
    if reason := gate(issue, result):
        return Verification(False, reason)
    messages = prompts.verify(issue, test_code, result.stdout, result.stderr)
    try:
        verdict = llm.structured(messages, Verdict, timeout=timeout)
    except ValueError:  # includes pydantic.ValidationError
        return Verification(False, "The verifier did not return a readable verdict.")
    traceback = extract_traceback(result) if verdict.matches_issue else None
    return Verification(verdict.matches_issue, verdict.reason, traceback)
