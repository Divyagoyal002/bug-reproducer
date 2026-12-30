"""The verifier's deterministic gate and the LLM client. No Docker or model needed."""

import json

import httpx
import pytest

from src.agent.llm import LLMClient, LLMError, ToolCall, parse_text_tool_calls
from src.agent.prompts import TOOLS
from src.evaluator.verifier import Verdict, gate, verify
from src.schemas import ExecutionResult


def result(exit_code, stdout="", timed_out=False, stderr=""):
    return ExecutionResult(
        exit_code=exit_code, stdout=stdout, stderr=stderr, timed_out=timed_out, duration_sec=1
    )


class NoModel:
    def structured(self, *args, **kwargs):
        raise AssertionError("the model must not be consulted")


@pytest.mark.parametrize(
    "run",
    [result(-1, timed_out=True), result(-1)]
    + [result(code) for code in (0, 2, 3, 4, 5)]
    + [
        result(1, "E   NameError: x\n\n../sandbox/test_repro.py:4: NameError\n"),
        result(1, "../sandbox/test_repro.py:1: ModuleNotFoundError\n"),
        result(1, "E       fixture 'client' not found\n"),
    ],
)
def test_gate_rejects_without_asking_the_model(run):
    assert not verify(NoModel(), "boom", "code", run).reproduced


@pytest.mark.parametrize(
    ("issue", "run"),
    [
        ("crash", result(1, "../sandbox/test_repro.py:4: AssertionError\n")),
        ("crash", result(1, "calc.py:2: NameError\n")),  # raised by the repo: a real bug
        ("ImportError on load", result(1, "../sandbox/test_repro.py:3: ImportError\n")),
        ("segfault", result(139, stderr="Fatal Python error: Segmentation fault")),
    ],
)
def test_gate_lets_runtime_failures_through(issue, run):
    assert gate(issue, run) is None


def test_unreadable_verdict_is_not_a_reproduction():
    class Garbled:
        def structured(self, messages, schema, timeout=None):
            return Verdict.model_validate_json("not json")

    assert not verify(Garbled(), "boom", "code", result(1)).reproduced


def test_text_tool_calls_are_recovered():
    content = (
        'Sure.\n```json\n{"name": "search_code", "arguments": {"pattern": "a{2}"}}\n```\n'
        '<tool_call>{"name": "read_file", "arguments": {"file_path": "x.py"}}</tool_call>\n'
        '{"name": "rm_rf", "arguments": {}}'
    )

    assert parse_text_tool_calls(content, {"search_code", "read_file"}) == [
        ToolCall("search_code", {"pattern": "a{2}"}),
        ToolCall("read_file", {"file_path": "x.py"}),
    ]


def client_replying(message, seen=None):
    def handler(request):
        if seen is not None:
            seen.append(json.loads(request.content))
        choice = {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", **message}}
        body = {"id": "1", "object": "chat.completion", "created": 0, "model": "m"}
        return httpx.Response(200, json=body | {"choices": [choice]})

    return LLMClient(http_client=httpx.Client(transport=httpx.MockTransport(handler)))


@pytest.mark.parametrize(
    "message",
    [
        {
            "content": None,
            "tool_calls": [
                {
                    "id": "1",
                    "type": "function",
                    "function": {"name": "search_code", "arguments": '{"pattern": "f"}'},
                }
            ],
        },
        {"content": '{"name": "search_code", "arguments": {"pattern": "f"}}'},
    ],
    ids=["native", "as-text"],
)
def test_client_reads_both_tool_call_styles(message):
    reply = client_replying(message).chat([{"role": "user", "content": "hi"}], tools=TOOLS)

    assert reply.tool_calls == [ToolCall("search_code", {"pattern": "f"})]


def test_client_requests_structured_output_and_env_overrides(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "other-model")
    seen = []
    client = client_replying({"content": '```json\n{"reason":"r","matches_issue":true}```'}, seen)

    verdict = client.structured([{"role": "user", "content": "hi"}], Verdict)

    assert verdict.matches_issue
    assert seen[0]["model"] == "other-model"
    assert seen[0]["response_format"]["type"] == "json_schema"


def test_client_wraps_connection_errors():
    client = LLMClient(base_url="http://127.0.0.1:1/v1")

    with pytest.raises(LLMError):
        client.chat([{"role": "user", "content": "hi"}], timeout=5)
