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
    2: "pytest could not collect the test (syntax or import error). Fix the test, and import "
    "only modules and names that appear in the repository files.",
    3: "pytest hit an internal or plugin error. Simplify the test.",
    4: "pytest usage or conftest error; no test ran.",
    5: "pytest found no tests. Define a function named test_*.",
}
_IMPORT_ERRORS = ("ImportError", "ModuleNotFoundError")
_OWN_ERRORS = ("NameError", "UnboundLocalError", "SyntaxError", "IndentationError", *_IMPORT_ERRORS)
# Python's wording when a call does not match the function's signature.
_BAD_CALL = re.compile(
    r"^E\s+TypeError: .*(?:positional argument|keyword argument|keyword-only argument"
    r"|multiple values for|takes no arguments)",
    re.MULTILINE,
)
# pytest ends each traceback with "<file>:<line>: <ExceptionName>".
_CRASH_LINE = re.compile(r"^(\S+\.py):(\d+): ([A-Za-z_][\w.]*)$", re.MULTILINE)
_TEST_FILE = "sandbox/test_repro.py"


class Verdict(BaseModel):
    # Field order matters: a small model judges better after restating both sides.
    reported_problem: str
    observed_failure: str
    is_valid: bool


@dataclass
class Verification:
    reproduced: bool
    reason: str
    matched_traceback: str | None = None


def _is_own_error(issue: str, test_code: str, output: str, line: int, error: str) -> bool:
    """Is an exception raised on a line of test_repro.py certainly the test's own fault?"""
    lines = test_code.splitlines()
    source = lines[line - 1].strip() if 0 < line <= len(lines) else ""
    if re.match(r"(raise|pytest\.fail)\b", source):
        return True
    # An issue about an import or signature failure may surface on the test's own line.
    if error == "TypeError":
        return bool(_BAD_CALL.search(output)) and error not in issue
    if error in _IMPORT_ERRORS:
        return error not in issue
    return error in _OWN_ERRORS


def gate(issue: str, result: ExecutionResult, test_code: str = "") -> str | None:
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
        for file, line, error in crashes
        if file.endswith(_TEST_FILE) and _is_own_error(issue, test_code, output, int(line), error)
    ]
    if crashes and len(own) == len(crashes):
        return f"{own[0]} raised by the test file itself, not by the repository. Fix the test."
    return None


def raised_at(stdout: str) -> str:
    """Say in words where pytest reports each exception, so the model need not infer it."""
    facts = []
    for file, line, error in _CRASH_LINE.findall(stdout):
        if file.endswith(_TEST_FILE):
            where = "test_repro.py (the test file)"
            if error == "AssertionError":
                where += ", by an assert checking the result"
        elif "site-packages" in file or file.startswith("/usr/"):
            where = f"a library ({file}:{line})"
        else:
            where = f"the repository's source code ({file}:{line})"
        facts.append(f"{error} was raised in {where}.")
    return "\n".join(dict.fromkeys(facts))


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
    if reason := gate(issue, result, test_code):
        return Verification(False, reason)
    messages = prompts.verify(
        issue, test_code, result.stdout, result.stderr, raised_at(result.stdout)
    )
    try:
        verdict = llm.structured(messages, Verdict, timeout=timeout)
    except ValueError:  # includes pydantic.ValidationError
        return Verification(False, "The verifier did not return a readable verdict.")
    traceback = extract_traceback(result) if verdict.is_valid else None
    return Verification(verdict.is_valid, verdict.observed_failure, traceback)
