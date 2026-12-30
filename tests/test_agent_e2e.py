"""The full loop with a scripted model and real Docker containers."""

import json
import time

import pytest

from src.agent import prompts
from src.agent.graph import ReproAgent
from src.agent.llm import LLMError, Reply, ToolCall
from src.evaluator.verifier import Verdict
from src.main import main
from src.schemas import AgentStatus, ReproReport

ISSUE = "average([]) crashes with ZeroDivisionError. It should return 0."

TYPO_TEST = """\
from stats import average

def test_empty():
    assert average(emtpy_list) == 0
"""
SYNTAX_ERROR_TEST = "def test_empty(:\n    pass\n"
GOOD_TEST = """\
from stats import average

def test_empty():
    assert average([]) == 0
"""


class ScriptedLLM:
    """Returns the given tests in order (repeating the last) and records every prompt."""

    def __init__(self, tests, verdicts=(True,)):
        self.tests = list(tests)
        self.verdicts = list(verdicts)
        self.prompts = []
        self.verifier_calls = 0
        self.writes = 0

    def chat(self, messages, tools=None, timeout=None):
        self.prompts.append(messages)
        task = messages[-1]["content"].rsplit("## Task", 1)[1]
        if "find the code involved" in task:
            return Reply(tool_calls=[ToolCall("search_code", {"pattern": "def average"})])
        if tools:
            return Reply(tool_calls=[ToolCall("read_file", {"file_path": "stats.py"})])
        self.writes += 1
        code = self.tests[min(self.writes, len(self.tests)) - 1]
        if callable(code):
            code = code(self.writes)
        return Reply(content=f"```python\n{code}```")

    def structured(self, messages, schema, timeout=None):
        self.prompts.append(messages)
        self.verifier_calls += 1
        matches = self.verdicts[min(self.verifier_calls, len(self.verdicts)) - 1]
        return Verdict(
            reported_problem="scripted", observed_failure="scripted verdict", is_valid=matches
        )


@pytest.fixture
def buggy(repo):
    (repo / "stats.py").write_text("def average(xs):\n    return sum(xs) / len(xs)\n")
    return repo


def run(llm, sandbox, repo, **kwargs):
    return ReproAgent(llm, sandbox, repo, **kwargs).run(str(repo), "abc123", ISSUE)


@pytest.mark.parametrize(
    ("broken", "feedback"),
    [(TYPO_TEST, "NameError"), (SYNTAX_ERROR_TEST, "syntax or import error")],
    ids=["name-error", "syntax-error"],
)
def test_ec01_broken_test_is_rejected_then_fixed(sandbox, buggy, broken, feedback):
    llm = ScriptedLLM([broken, GOOD_TEST])

    state = run(llm, sandbox, buggy)

    assert state.status == AgentStatus.REPRODUCED
    assert state.iteration == 2
    assert llm.verifier_calls == 1  # the broken test never reached the model
    writes = [p for p in llm.prompts if "one test function" in p[-1]["content"]]
    assert feedback in writes[1][-1]["content"]
    assert "ZeroDivisionError" in state.matched_traceback
    assert state.current_test_code == GOOD_TEST
    assert "stats.py" in state.files_read


def test_ec02_unreproducible_bug_stops_at_max_iterations(sandbox, repo):
    (repo / "stats.py").write_text("def average(xs):\n    return sum(xs) / len(xs) if xs else 0\n")
    # A different (passing) test each time, so every attempt really runs.
    llm = ScriptedLLM([lambda n: f"{GOOD_TEST}    assert {n} == {n}\n"])

    state = run(llm, sandbox, repo)

    assert state.status == AgentStatus.NOT_REPRODUCED
    assert state.iteration == 6
    assert len(state.tried_tests) == 6
    assert llm.verifier_calls == 0
    assert "Gave up after 6 attempts" in state.verification_reason
    assert state.search_history == ["def average in ."]  # duplicates were not re-run
    assert state.matched_traceback is None


def test_llm_gate_can_reject_a_runtime_failure(sandbox, buggy):
    second = GOOD_TEST.replace("== 0", "== 0.0")
    llm = ScriptedLLM([GOOD_TEST, second], verdicts=(False, True))

    state = run(llm, sandbox, buggy)

    assert state.status == AgentStatus.REPRODUCED
    assert state.iteration == 2
    assert llm.verifier_calls == 2


def test_repeated_identical_test_is_not_rerun(sandbox, repo):
    (repo / "stats.py").write_text("def average(xs):\n    return 0\n")
    llm = ScriptedLLM([GOOD_TEST])

    state = run(llm, sandbox, repo)

    assert state.status == AgentStatus.NOT_REPRODUCED
    assert state.iteration == 6
    assert len(state.tried_tests) == 1
    assert "identical" in state.verification_reason


def test_prompts_stay_within_the_context_budget(sandbox, buggy):
    body = ("    # " + "x" * 200 + "\n") * 140
    (buggy / "stats.py").write_text(f"def average(xs):\n{body}    return sum(xs) / len(xs)\n")
    llm = ScriptedLLM([TYPO_TEST, GOOD_TEST])

    ReproAgent(llm, sandbox, buggy).run(str(buggy), "abc", ISSUE + "\ntrace " * 20_000)

    sizes = [sum(len(m["content"]) for m in messages) for messages in llm.prompts]
    assert max(sizes) <= prompts.MAX_PROMPT_CHARS


def test_time_budget_with_no_test_run_is_an_error(sandbox, buggy):
    llm = ScriptedLLM([GOOD_TEST])

    state = run(llm, sandbox, buggy, max_seconds=0)

    assert state.status == AgentStatus.ERROR
    assert "Time budget" in state.verification_reason
    assert llm.prompts == []


def test_time_budget_after_a_test_is_not_reproduced(sandbox, repo):
    (repo / "stats.py").write_text("def average(xs):\n    return 0\n")

    class Slow(ScriptedLLM):
        def chat(self, messages, tools=None, timeout=None):
            if self.writes:
                time.sleep(timeout)  # the model stalls after the first attempt
            return super().chat(messages, tools, timeout)

    state = run(Slow([GOOD_TEST]), sandbox, repo, max_seconds=8)

    assert state.status == AgentStatus.NOT_REPRODUCED
    assert state.iteration == 1
    assert "Time budget" in state.verification_reason


def test_unreachable_model_ends_in_error(sandbox, buggy):
    class Down(ScriptedLLM):
        def chat(self, messages, tools=None, timeout=None):
            raise LLMError("connection refused")

    state = run(Down([GOOD_TEST]), sandbox, buggy)

    assert state.status == AgentStatus.ERROR
    assert "connection refused" in state.verification_reason


def test_cli_writes_both_reports(sandbox, buggy, tmp_path):
    out = tmp_path / "out"

    code = main(
        ["--repo", str(buggy), "--issue", ISSUE, "--out", str(out)], llm=ScriptedLLM([GOOD_TEST])
    )

    assert code == 0
    report = ReproReport.model_validate(json.loads((out / "report.json").read_text()))
    assert report.status == "REPRODUCED"
    assert report.iterations_used == 1
    assert report.repro_test_code == GOOD_TEST
    markdown = (out / "report.md").read_text()
    assert "REPRODUCED" in markdown and "ZeroDivisionError" in markdown


def test_cli_reports_workspace_errors(tmp_path):
    code = main(
        ["--repo", str(tmp_path / "nope"), "--issue", "x", "--out", str(tmp_path / "out")],
        llm=ScriptedLLM([GOOD_TEST]),
    )

    assert code == 2
    assert json.loads((tmp_path / "out" / "report.json").read_text())["status"] == "ERROR"
