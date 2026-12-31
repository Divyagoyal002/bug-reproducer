"""Logging, run steps, the streaming endpoint and failure handling. No Docker or model needed."""

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import httpx
import httpx2
import pytest
from fastapi.testclient import TestClient

from src import main, service, web
from src.agent.llm import AnthropicClient, LLMClient, LLMError, Reply, ToolCall
from src.evaluator.verifier import Verdict
from src.runlog import MAX_STEP_LINES, recording, redact, step
from src.sandbox.workspace import Workspace, checkout
from src.schemas import ExecutionResult, ReproReport

client = TestClient(web.app)
ROOT = Path(__file__).resolve().parents[1]
REQUEST = {"repo_url": "https://github.com/owner/repo", "issue": "average([]) crashes"}


class FakeLLM:
    """Searches, reads, writes a new test each attempt, and accepts the second one."""

    def __init__(self):
        self.writes = 0
        self.verdicts = [False, True]

    def chat(self, messages, tools=None, timeout=None):
        if tools:
            return Reply(tool_calls=[ToolCall("search_code", {"pattern": "def average"})])
        self.writes += 1
        return Reply(content=f"```python\ndef test_average():\n    assert {self.writes} == 0\n```")

    def structured(self, messages, schema, timeout=None):
        valid = self.verdicts.pop(0)
        return Verdict(reported_problem="p", observed_failure="observed", is_valid=valid)


class FakeSandbox:
    timeout_sec = 30

    def run_test(self, repo_path, code):
        return ExecutionResult(
            exit_code=1, stdout="E   assert 1 == 0", stderr="", timed_out=False, duration_sec=0.1
        )


@pytest.fixture
def pipeline(monkeypatch, tmp_path):
    """The real agent loop over a fake model, workspace and sandbox."""
    (tmp_path / "stats.py").write_text("def average(xs):\n    return sum(xs) / len(xs)\n")
    workspace = Workspace(path=tmp_path, short_sha="abc123", image="image:test")
    monkeypatch.setattr(main, "prepare_workspace", lambda repo, commit: workspace)
    monkeypatch.setattr(main, "get_sandbox", lambda image: FakeSandbox())
    llm = FakeLLM()
    monkeypatch.setattr(main, "create_llm", lambda: llm)
    return llm


def events_of(response):
    return [json.loads(line) for line in response.text.splitlines()]


def test_the_stream_reports_each_step_then_the_result(pipeline):
    response = client.post("/api/reproduce/stream", json=REQUEST)

    assert response.headers["content-type"].startswith("application/x-ndjson")
    events = events_of(response)
    report = events[-1]["report"]
    assert events[-1]["type"] == "result"
    assert report["status"] == "REPRODUCED"
    assert [(s["name"], s["status"]) for s in report["steps"]] == [
        ("Set up run", "success"),
        ("Plan and search", "success"),
        ("Explore code (attempt 1/6)", "success"),
        ("Write test (attempt 1/6)", "success"),
        ("Run test (attempt 1/6)", "success"),
        ("Verify result (attempt 1/6)", "warning"),  # rejected
        ("Explore code (attempt 2/6)", "success"),
        ("Write test (attempt 2/6)", "success"),
        ("Run test (attempt 2/6)", "success"),
        ("Verify result (attempt 2/6)", "success"),
    ]
    assert all(s["duration_sec"] is not None and s["lines"] for s in report["steps"])

    # What was streamed adds up to what the report holds.
    for index, saved in enumerate(report["steps"]):
        mine = [e for e in events if e.get("index") == index]
        assert [e["line"] for e in mine if e["type"] == "log"] == saved["lines"]
        assert [e["step"]["status"] for e in mine if e["type"] == "step"][0] == "running"

    run_test = report["steps"][4]["lines"]
    assert "E   assert 1 == 0" in run_test
    assert any(line.startswith("exit code 1") for line in run_test)


def test_the_plain_endpoint_returns_the_same_steps(pipeline):
    report = client.post("/api/reproduce", json=REQUEST).json()

    assert report["run_id"]
    assert report["steps"][0]["name"] == "Set up run"


def test_a_model_failure_marks_its_step_and_is_logged(pipeline, monkeypatch, caplog):
    def refuse(*args, **kwargs):
        raise LLMError("AuthenticationError: bad key")

    monkeypatch.setattr(pipeline, "chat", refuse)

    report = client.post("/api/reproduce", json=REQUEST).json()

    assert report["status"] == "ERROR"
    last = report["steps"][-1]
    assert (last["name"], last["status"]) == ("Plan and search", "failure")
    assert "ERROR: LLM error: AuthenticationError: bad key" in last["lines"]
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any(m.startswith("run finished: ERROR") and "bad key" in m for m in errors)


def test_an_unexpected_exception_is_an_error_report(pipeline, monkeypatch, caplog):
    def explode(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(pipeline, "chat", explode)

    response = client.post("/api/reproduce", json=REQUEST)

    assert response.status_code == 200
    report = response.json()
    assert report["status"] == "ERROR"
    assert "RuntimeError: boom" in report["summary"]
    assert report["run_id"] in report["summary"]
    assert report["steps"][-1]["status"] == "failure"
    assert any(r.exc_info for r in caplog.records)  # the traceback is in the server log
    assert "Traceback" not in response.text


def test_a_bad_backend_during_a_run_is_an_error_report(pipeline, monkeypatch):
    monkeypatch.setenv("SANDBOX_BACKEND", "nonsense")

    report = client.post("/api/reproduce", json=REQUEST).json()

    assert report["status"] == "ERROR"
    assert "SANDBOX_BACKEND must be" in report["summary"]


def test_the_stream_needs_the_token(monkeypatch):
    monkeypatch.setenv("ACCESS_TOKEN", "s3cret")

    assert client.post("/api/reproduce/stream", json=REQUEST).status_code == 401


def test_the_stream_allows_one_run_at_a_time_and_frees_the_lock(pipeline):
    with service._running:
        assert client.post("/api/reproduce/stream", json=REQUEST).status_code == 429

    client.post("/api/reproduce/stream", json=REQUEST)

    assert not service._running.locked()


def test_a_failure_outside_the_pipeline_ends_the_stream_cleanly(monkeypatch):
    def explode(*args):
        raise RuntimeError("secret internals")

    monkeypatch.setattr(service, "run_pipeline", explode)

    events = events_of(client.post("/api/reproduce/stream", json=REQUEST))

    assert events == [{"type": "error", "detail": "The run failed. Check the server log."}]
    assert not service._running.locked()


# The Anthropic SDK takes httpx2 objects, the OpenAI one httpx.
@pytest.mark.parametrize(("client_type", "http"), [(LLMClient, httpx), (AnthropicClient, httpx2)])
def test_a_web_page_from_the_model_url_is_an_llm_error(client_type, http):
    page = http.MockTransport(lambda request: http.Response(200, html="<html>hello</html>"))
    llm = client_type(model="m", api_key="k", http_client=http.Client(transport=page))

    with pytest.raises(LLMError, match="check the base URL"):
        llm.chat([{"role": "user", "content": "hi"}])


def test_keys_url_credentials_and_the_home_path_are_redacted(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk-abcdefgh12345")

    text = redact(f"gsk-abcdefgh12345 https://me:pw@host/r {Path.home()}/x")

    assert text == "*** https://***@host/r ~/x"

    with recording() as run, step("s"):
        logging.getLogger("src.test").info("key is %s", "gsk-abcdefgh12345")
    assert run.steps[0].lines == ["key is ***"]


def test_step_logs_are_capped():
    with recording() as run, step("noisy"):
        for number in range(MAX_STEP_LINES + 50):
            logging.getLogger("src.test").debug("line %d", number)

    assert len(run.steps[0].lines) == MAX_STEP_LINES + 1
    assert run.steps[0].lines[-1] == "[more lines were cut]"


def test_cli_rejects_an_unusable_out_before_running(monkeypatch, tmp_path, capsys):
    ran = []
    monkeypatch.setattr(main, "run_pipeline", lambda *args: ran.append(args))
    out = tmp_path / "file"
    out.write_text("")

    with pytest.raises(SystemExit) as stopped:
        main.main(["--repo", ".", "--issue", "x", "--out", str(out)])

    assert stopped.value.code == 2
    assert "--out is not a usable directory" in capsys.readouterr().err
    assert ran == []


def test_cli_prints_the_report_if_it_cannot_be_written(monkeypatch, tmp_path, capsys):
    report = ReproReport(
        status="REPRODUCED", iterations_used=1, total_duration_sec=1, summary="found it"
    )
    monkeypatch.setattr(main, "run_pipeline", lambda *args: (report, None))
    (tmp_path / "report.json").mkdir()

    code = main.main(["--repo", ".", "--issue", "x", "--out", str(tmp_path)])

    assert code == 2
    assert "found it" in capsys.readouterr().out


def test_cli_rejects_a_bad_backend(monkeypatch, capsys):
    monkeypatch.setenv("SANDBOX_BACKEND", "nonsense")

    with pytest.raises(SystemExit):
        main.main(["--repo", ".", "--issue", "x"])

    assert "SANDBOX_BACKEND must be" in capsys.readouterr().err


def test_the_web_app_does_not_start_with_a_bad_backend():
    env = os.environ | {"MODE": "LOCAL_LLM", "SANDBOX_BACKEND": "nonsense"}

    done = subprocess.run(
        [sys.executable, "-c", "import src.web"], cwd=ROOT, env=env, capture_output=True, text=True
    )

    assert done.returncode != 0
    assert "SANDBOX_BACKEND must be" in done.stderr


def test_e2b_accepts_a_local_repo_outside_the_home_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setenv("SANDBOX_BACKEND", "e2b")

    path, _ = checkout(str(tmp_path))

    assert path == tmp_path.resolve()


def test_the_page_shows_run_steps():
    page = client.get("/").text

    assert 'id="steps"' in page and 'id="run-steps"' in page
    assert "/api/reproduce/stream" in page
    assert "estimated from elapsed time" not in page


def rate_limited_llm(client_type, http, refusals, retry_after):
    """A client whose server answers 429 `refusals` times, then succeeds."""
    seen = []

    def handler(request):
        seen.append(request)
        if len(seen) <= refusals:
            headers = {"retry-after": retry_after}
            return http.Response(429, headers=headers, json={"error": {"message": "slow down"}})
        if client_type is LLMClient:
            message = {"role": "assistant", "content": "ok"}
            body = {"choices": [{"index": 0, "finish_reason": "stop", "message": message}]}
            body |= {"id": "1", "object": "chat.completion", "created": 0, "model": "m"}
        else:
            body = {"id": "1", "type": "message", "role": "assistant", "model": "m"}
            body |= {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"}
            body |= {"stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}
        return http.Response(200, json=body)

    transport = http.Client(transport=http.MockTransport(handler))
    return client_type(model="m", api_key="k", http_client=transport), seen


CLIENTS = [(LLMClient, httpx), (AnthropicClient, httpx2)]
HI = [{"role": "user", "content": "hi"}]


@pytest.mark.parametrize(("client_type", "http"), CLIENTS)
def test_a_short_rate_limit_is_waited_out(client_type, http, caplog):
    llm, seen = rate_limited_llm(client_type, http, refusals=2, retry_after="0")

    assert llm.chat(HI, timeout=30).content == "ok"
    assert len(seen) == 3
    assert "rate limited by the model provider" in caplog.text


@pytest.mark.parametrize(("client_type", "http"), CLIENTS)
@pytest.mark.parametrize(
    ("retry_after", "timeout"),
    [("20", 10), ("3600", None)],
    ids=["longer-than-the-time-left", "a-daily-quota"],
)
def test_a_long_rate_limit_fails_at_once(client_type, http, retry_after, timeout):
    llm, seen = rate_limited_llm(client_type, http, refusals=1, retry_after=retry_after)

    with pytest.raises(LLMError, match="RateLimitError"):
        llm.chat(HI, timeout=timeout)
    assert len(seen) == 1


def test_rate_limit_retries_are_limited():
    llm, seen = rate_limited_llm(LLMClient, httpx, refusals=99, retry_after="0")

    with pytest.raises(LLMError, match="RateLimitError"):
        llm.chat(HI, timeout=30)
    assert len(seen) == 6
