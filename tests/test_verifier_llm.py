"""The verifier's deterministic gate and the LLM client. No Docker or model needed."""

import json

import httpx
import httpx2
import pytest

from src.agent.llm import (
    AnthropicClient,
    LLMClient,
    LLMError,
    ToolCall,
    create_llm,
    parse_text_tool_calls,
)
from src.agent.prompts import TOOLS
from src.evaluator.verifier import Verdict, gate, raised_at, verify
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


BAD_CALL = "E       TypeError: f() missing 1 required positional argument: 'x'\n\n"
AT_TEST_LINE_2 = "../sandbox/test_repro.py:2: "


@pytest.mark.parametrize(
    ("test_code", "stdout"),
    [
        ("def test_a():\n    f()\n", BAD_CALL + AT_TEST_LINE_2 + "TypeError\n"),
        ("def test_a():\n    raise ZeroDivisionError\n", AT_TEST_LINE_2 + "ZeroDivisionError\n"),
        ("def test_a():\n    pytest.fail('bug')\n", AT_TEST_LINE_2 + "Failed\n"),
    ],
    ids=["wrong-arguments", "explicit-raise", "pytest-fail"],
)
def test_gate_rejects_mistakes_made_by_the_test(test_code, stdout):
    assert gate("ZeroDivisionError", result(1, stdout), test_code)


@pytest.mark.parametrize(
    ("issue", "stdout"),
    [
        # The signature itself is the reported bug.
        ("TypeError: unexpected keyword", BAD_CALL + AT_TEST_LINE_2 + "TypeError\n"),
        # Wrong arguments passed inside the repository, not by the test.
        ("crash", BAD_CALL + "pkg/core.py:9: TypeError\n"),
        ("crash", AT_TEST_LINE_2 + "TypeError\n"),  # not a signature mismatch
    ],
)
def test_gate_leaves_other_type_errors_to_the_model(issue, stdout):
    assert gate(issue, result(1, stdout), "def test_a():\n    f()\n") is None


def test_model_is_told_where_the_exception_was_raised():
    seen = []

    class Recording:
        def structured(self, messages, schema, timeout=None):
            seen.extend(messages)
            return Verdict(reported_problem="p", observed_failure="f", is_valid=True)

    stdout = "../sandbox/test_repro.py:2: \n_ _\nshop/cart.py:13: ZeroDivisionError\n"
    outcome = verify(Recording(), "crash", "code", result(1, stdout))

    assert outcome.reproduced
    assert "repository's source code (shop/cart.py:13)" in seen[1]["content"]
    assert "is_valid MUST be true" in seen[1]["content"]
    assert "strict reviewer" in seen[0]["content"]
    assert "by an assert" in raised_at("../sandbox/test_repro.py:4: AssertionError\n")
    assert "a library" in raised_at("/usr/lib/python3.11/json/decoder.py:3: ValueError\n")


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
    client = client_replying(
        {"content": '```json\n{"reported_problem":"p","observed_failure":"f","is_valid":true}```'},
        seen,
    )

    verdict = client.structured([{"role": "user", "content": "hi"}], Verdict)

    assert verdict.is_valid
    assert seen[0]["model"] == "other-model"
    assert seen[0]["response_format"]["type"] == "json_schema"


def test_client_wraps_connection_errors():
    client = LLMClient(base_url="http://127.0.0.1:1/v1")

    with pytest.raises(LLMError):
        client.chat([{"role": "user", "content": "hi"}], timeout=5)


def claude_replying(content, stop_reason="end_turn", seen=None, model="claude-haiku-4-5"):
    def handler(request):
        if seen is not None:
            seen.append((request, json.loads(request.content)))
        body = {"id": "1", "type": "message", "role": "assistant", "model": model}
        usage = {"input_tokens": 1, "output_tokens": 1}
        reply = {"content": content, "stop_reason": stop_reason, "usage": usage}
        return httpx2.Response(200, json=body | reply)

    return create_llm(
        model,
        "https://api.anthropic.com/v1/",
        "test-key",
        httpx2.Client(transport=httpx2.MockTransport(handler)),
    )


CHAT = [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}]


@pytest.mark.parametrize(
    ("model", "expected"),
    [("claude-haiku-4-5", AnthropicClient), ("gpt-4o-mini", LLMClient), (None, LLMClient)],
)
def test_factory_picks_the_client_from_the_model_name(monkeypatch, model, expected):
    monkeypatch.delenv("LLM_MODEL", raising=False)

    assert type(create_llm(model, api_key="test-key")) is expected


def test_claude_client_translates_the_request_and_reads_tool_calls():
    seen = []
    call = {"type": "tool_use", "id": "t1", "name": "search_code", "input": {"pattern": "f"}}

    reply = claude_replying([call], "tool_use", seen).chat(CHAT, tools=TOOLS)

    assert reply.tool_calls == [ToolCall("search_code", {"pattern": "f"})]
    request, body = seen[0]
    assert request.url.path == "/v1/messages"
    assert body["system"] == "be brief"
    assert body["messages"] == CHAT[1:]
    assert body["tools"][0]["input_schema"] == TOOLS[0]["function"]["parameters"]
    assert "temperature" not in body
    assert "fallbacks" not in body


def test_claude_client_asks_for_refusal_fallbacks_where_supported():
    seen = []

    claude_replying([], seen=seen, model="claude-sonnet-5-6").chat(CHAT)

    request, body = seen[0]
    assert body["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in request.headers["anthropic-beta"]


def test_claude_client_drops_tool_calls_from_a_cut_off_reply():
    call = {"type": "tool_use", "id": "t1", "name": "search_code", "input": {}}

    assert claude_replying([call], "max_tokens").chat(CHAT, tools=TOOLS).tool_calls == []


def test_claude_client_returns_a_structured_verdict():
    seen = []
    text = '{"reported_problem":"p","observed_failure":"f","is_valid":true}'
    client = claude_replying([{"type": "text", "text": text}], seen=seen)

    assert client.structured(CHAT, Verdict).is_valid
    output_format = seen[0][1]["output_config"]["format"]
    assert output_format["type"] == "json_schema"
    assert output_format["schema"]["additionalProperties"] is False


def test_claude_client_reports_a_refusal_as_an_error():
    with pytest.raises(LLMError):
        claude_replying([], "refusal").chat(CHAT)
