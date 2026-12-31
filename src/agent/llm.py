"""Thin model clients: native Anthropic in CLAUDE mode, OpenAI-compatible for the rest."""

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Protocol, TypeVar

import anthropic
import openai
from pydantic import BaseModel

from src.config import CLAUDE_MODEL, GROQ_MODEL, OLLAMA_MODEL, OLLAMA_URL, load_settings

log = logging.getLogger(__name__)

MAX_OUTPUT_TOKENS = 1200
# Groq's reasoning models spend part of the output limit on thinking.
GROQ_MAX_OUTPUT_TOKENS = 4000
TEMPERATURE = 0.2
# Higher than MAX_OUTPUT_TOKENS: on Claude models that think by default, thinking counts too.
CLAUDE_MAX_OUTPUT_TOKENS = 8000
# Claude models on which the API can retry a refused request on another model.
CLAUDE_FALLBACK_PREFIXES = (
    "claude-opus-5",
    "claude-sonnet-5-5",
    "claude-sonnet-5-6",
    "claude-fable-5-1",
    "claude-fable-5-2",
)

Schema = TypeVar("Schema", bound=BaseModel)

_NOT_AN_API = "the model endpoint did not return a model reply; check the base URL"
MAX_RATE_LIMIT_RETRIES = 5
# A longer wait than this means a daily or hourly quota, which a run cannot sit out.
MAX_RATE_LIMIT_WAIT_SEC = 60


class LLMError(Exception):
    """The model endpoint could not be reached or refused the request."""


@dataclass
class ToolCall:
    name: str
    arguments: dict


@dataclass
class Reply:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)


class LLM(Protocol):
    def chat(
        self, messages: list[dict], tools: list[dict] | None = None, timeout: float | None = None
    ) -> Reply: ...

    def structured(
        self, messages: list[dict], schema: type[Schema], timeout: float | None = None
    ) -> Schema: ...


def parse_text_tool_calls(content: str, names: set[str]) -> list[ToolCall]:
    """Recover tool calls written as JSON in the message text.

    qwen2.5-coder on Ollama often does this instead of using `tool_calls`.
    """
    decoder = json.JSONDecoder()
    calls: list[ToolCall] = []
    position = content.find("{")
    while position != -1:
        try:
            value, end = decoder.raw_decode(content, position)
        except ValueError:
            position = content.find("{", position + 1)
            continue
        if isinstance(value, dict) and value.get("name") in names:
            arguments = value.get("arguments", value.get("parameters", {}))
            if isinstance(arguments, dict):
                calls.append(ToolCall(value["name"], arguments))
        position = content.find("{", end)
    return calls


def _arguments(raw: str) -> dict:
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _retry_after(error, attempt: int) -> float:
    """Seconds the server asks us to wait, or a growing delay if it does not say."""
    try:
        return max(float(error.response.headers["retry-after"]), 0.0)
    except (KeyError, ValueError):
        return 2.0 ** (attempt + 1)


def _wait_out_rate_limits(create, timeout: float | None):
    """Call `create(seconds_left)`, retrying a rate limit while the time budget allows.

    The SDKs' own retries stay off, because they do not know the run's deadline.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    attempt = 0
    while True:
        try:
            return create(None if deadline is None else deadline - time.monotonic())
        except (openai.RateLimitError, anthropic.RateLimitError) as exc:
            wait = _retry_after(exc, attempt)
            left = float("inf") if deadline is None else deadline - time.monotonic()
            too_long = wait > MAX_RATE_LIMIT_WAIT_SEC or wait >= left - 1
            if attempt == MAX_RATE_LIMIT_RETRIES or too_long:
                raise
            log.warning("rate limited by the model provider, retrying in %.1fs", wait)
            time.sleep(wait)
            attempt += 1


class LLMClient:
    def __init__(
        self,
        model: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        http_client=None,
    ) -> None:
        settings = load_settings()
        configured = settings.mode != "CLAUDE"
        self.model = model or (settings.model if configured else OLLAMA_MODEL)
        # The configured key goes only to the configured URL, never to one passed in.
        if base_url is None and configured:
            base_url, api_key = settings.base_url, api_key or settings.api_key
        base_url = base_url or OLLAMA_URL
        groq = "groq.com" in base_url
        self.max_tokens = GROQ_MAX_OUTPUT_TOKENS if groq else MAX_OUTPUT_TOKENS
        self._client = openai.OpenAI(
            base_url=base_url,
            # Never None: the SDK would then send OPENAI_API_KEY to this server.
            api_key=api_key or "not-set",
            max_retries=0,  # retries would blow through the run's time budget
            http_client=http_client,
        )

    def _complete(self, messages: list[dict], timeout: float | None, **extra):
        started = time.monotonic()
        try:
            response = _wait_out_rate_limits(
                lambda seconds: self._client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    temperature=TEMPERATURE,
                    max_tokens=self.max_tokens,
                    timeout=seconds,
                    **extra,
                ),
                timeout,
            )
        except openai.OpenAIError as exc:
            raise LLMError(f"{type(exc).__name__}: {exc}") from exc
        # A wrong base URL can answer 200 with a web page, which the SDK passes through.
        if not hasattr(response, "choices"):
            raise LLMError(_NOT_AN_API)
        if not response.choices:
            raise LLMError("the model endpoint returned no choices")
        log.info("model %s replied in %.1fs", GROQ_MODEL, time.monotonic() - started)
        return response.choices[0].message

    def chat(
        self, messages: list[dict], tools: list[dict] | None = None, timeout: float | None = None
    ) -> Reply:
        message = self._complete(messages, timeout, **({"tools": tools} if tools else {}))
        content = message.content or ""
        calls = [
            ToolCall(call.function.name, _arguments(call.function.arguments))
            for call in message.tool_calls or []
        ]
        if tools and not calls:
            calls = parse_text_tool_calls(content, {tool["function"]["name"] for tool in tools})
        return Reply(content, calls)

    def structured(
        self, messages: list[dict], schema: type[Schema], timeout: float | None = None
    ) -> Schema:
        """Ask for JSON matching `schema`. Raises ValueError if the model does not comply."""
        response_format = {
            "type": "json_schema",
            "json_schema": {"name": schema.__name__, "schema": schema.model_json_schema()},
        }
        message = self._complete(messages, timeout, response_format=response_format)
        content = (message.content or "").strip()
        # Some servers ignore response_format and wrap the object in prose or a fence.
        start, end = content.find("{"), content.rfind("}")
        return schema.model_validate_json(content[start : end + 1])


class AnthropicClient:
    """Claude through the Messages API. Takes and returns the same shapes as LLMClient."""

    def __init__(
        self,
        model: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        http_client=None,
    ) -> None:
        settings = load_settings()
        configured = settings.mode == "CLAUDE"
        self.model = model or (settings.model if configured else CLAUDE_MODEL)
        if base_url is None and configured:
            base_url, api_key = settings.base_url, api_key or settings.api_key
        if base_url:  # the SDK appends /v1/messages itself
            base_url = base_url.rstrip("/").removesuffix("/v1")
        self._client = anthropic.Anthropic(
            base_url=base_url or None,
            # None lets the SDK use ANTHROPIC_API_KEY or a signed-in profile.
            api_key=api_key or None,
            max_retries=0,
            http_client=http_client,
        )

    def _complete(self, messages: list[dict], timeout: float | None, **extra):
        # No temperature: newer Claude models and API versions reject it.
        if system := "\n\n".join(m["content"] for m in messages if m["role"] == "system"):
            extra["system"] = system
        if self.model.startswith(CLAUDE_FALLBACK_PREFIXES):
            extra |= {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
        started = time.monotonic()
        try:
            response = _wait_out_rate_limits(
                lambda seconds: self._client.beta.messages.create(
                    model=self.model,
                    max_tokens=CLAUDE_MAX_OUTPUT_TOKENS,
                    messages=[m for m in messages if m["role"] != "system"],
                    # Passing None would switch the SDK's default timeout off.
                    **({} if seconds is None else {"timeout": seconds}),
                    **extra,
                ),
                timeout,
            )
        # The SDK raises TypeError when it finds no credentials at all.
        except (anthropic.AnthropicError, TypeError) as exc:
            raise LLMError(f"{type(exc).__name__}: {exc}") from exc
        if not hasattr(response, "stop_reason"):
            raise LLMError(_NOT_AN_API)
        log.info("model %s replied in %.1fs", GROQ_MODEL, time.monotonic() - started)
        if response.stop_reason == "refusal":
            raise LLMError("the model declined the request")
        return response

    def chat(
        self, messages: list[dict], tools: list[dict] | None = None, timeout: float | None = None
    ) -> Reply:
        extra = {}
        if tools:
            extra["tools"] = [
                {
                    "name": tool["function"]["name"],
                    "description": tool["function"]["description"],
                    "input_schema": tool["function"]["parameters"],
                }
                for tool in tools
            ]
        response = self._complete(messages, timeout, **extra)
        calls = []
        # A reply cut off at max_tokens can carry incomplete tool input.
        if response.stop_reason == "tool_use":
            calls = [ToolCall(b.name, b.input) for b in response.content if b.type == "tool_use"]
        return Reply(_text(response), calls)

    def structured(
        self, messages: list[dict], schema: type[Schema], timeout: float | None = None
    ) -> Schema:
        """Ask for JSON matching `schema`. Raises ValueError if the model does not comply."""
        output_format = {"type": "json_schema", "schema": anthropic.transform_schema(schema)}
        response = self._complete(messages, timeout, output_config={"format": output_format})
        if response.stop_reason != "end_turn":
            raise ValueError(f"no usable output: {response.stop_reason}")
        return schema.model_validate_json(_text(response))


def _text(response) -> str:
    return "".join(block.text for block in response.content if block.type == "text")


def create_llm(
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    http_client=None,
) -> LLM:
    """The client for MODE. A `model` passed in picks the client by its name instead."""
    if model:
        claude = model.startswith("claude-")
    else:
        settings = load_settings()
        claude = settings.mode == "CLAUDE"
        if settings.ignored_llm_overrides:
            log.warning(
                "Ignoring LLM_BASE_URL, LLM_API_KEY and LLM_MODEL: they are for a different "
                "provider than MODE=%s",
                settings.mode,
            )
    client = AnthropicClient if claude else LLMClient
    return client(model, base_url, api_key, http_client)
