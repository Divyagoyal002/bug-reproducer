"""MODE-based settings. conftest clears every provider variable before each test."""

import json

import httpx
import pytest

from src import config, main
from src.agent.llm import AnthropicClient, LLMClient, create_llm
from src.sandbox.factory import sandbox_backend

ALL_PROVIDERS = {
    "OLLAMA_API_KEY": "ollama-key",
    "GROQ_API_KEY": "groq-key",
    "CLAUDE_API_KEY": "claude-key",
}


@pytest.fixture
def env(monkeypatch):
    def set_env(**values):
        for name, value in values.items():
            monkeypatch.setenv(name, value)

    return set_env


@pytest.mark.parametrize(
    ("mode", "base_url", "api_key", "model", "backend", "client"),
    [
        ("LOCAL_LLM", config.OLLAMA_URL, "ollama", "qwen2.5-coder:7b", "docker", LLMClient),
        ("GROQ", config.GROQ_URL, None, "openai/gpt-oss-120b", "e2b", LLMClient),
        ("CLAUDE", config.CLAUDE_URL, None, "claude-haiku-4-5", "e2b", AnthropicClient),
    ],
)
def test_each_mode_has_its_own_defaults(env, mode, base_url, api_key, model, backend, client):
    env(MODE=mode.lower())  # not case-sensitive

    settings = config.load_settings()

    assert (settings.mode, settings.base_url, settings.api_key) == (mode, base_url, api_key)
    assert (settings.model, settings.sandbox_backend) == (model, backend)
    assert sandbox_backend() == backend
    llm = create_llm(api_key="test-key")
    assert type(llm) is client
    assert llm.model == model


@pytest.mark.parametrize(
    ("mode", "prefix"), [("LOCAL_LLM", "OLLAMA"), ("GROQ", "GROQ"), ("CLAUDE", "CLAUDE")]
)
def test_each_mode_reads_only_its_own_block(env, mode, prefix):
    env(MODE=mode, **ALL_PROVIDERS)
    env(**{f"{prefix}_BASE_URL": "https://proxy.example/v1", f"{prefix}_MODEL": "my-model"})

    settings = config.load_settings()

    assert settings.base_url == "https://proxy.example/v1"
    assert settings.api_key == f"{prefix.lower()}-key"
    assert settings.model == "my-model"


def test_mode_defaults_to_local_llm(monkeypatch):
    monkeypatch.delenv("MODE")

    settings = config.load_settings()

    assert (settings.mode, settings.sandbox_backend) == ("LOCAL_LLM", "docker")


@pytest.mark.parametrize("value", ["openai", "LOCAL", "claude-haiku-4-5"])
def test_unknown_mode_is_rejected(env, value):
    env(MODE=value)

    with pytest.raises(ValueError, match="MODE must be one of LOCAL_LLM, GROQ, CLAUDE"):
        config.load_settings()


def test_the_cli_reports_an_unknown_mode(env, capsys):
    env(MODE="nope")

    with pytest.raises(SystemExit):
        main.main(["--repo", ".", "--issue", "x"])

    assert "MODE must be one of" in capsys.readouterr().err


@pytest.mark.parametrize(
    "url", ["https://groq.com", "https://groq.com/", "https://api.groq.com", config.GROQ_URL]
)
def test_the_groq_website_address_is_corrected(env, url):
    env(MODE="GROQ", GROQ_BASE_URL=url)

    assert config.load_settings().base_url == config.GROQ_URL


@pytest.mark.parametrize(
    ("mode", "url"),
    [
        ("GROQ", "https://api.anthropic.com/v1/"),
        ("LOCAL_LLM", "https://api.anthropic.com/v1/"),
        ("LOCAL_LLM", "https://api.groq.com/openai/v1"),
        ("CLAUDE", "http://localhost:11434/v1"),
        ("CLAUDE", "https://groq.com"),
        ("GROQ", "http://localhost:11434/v1"),
    ],
)
def test_another_providers_overrides_are_ignored(env, mode, url):
    env(MODE=mode, LLM_BASE_URL=url, LLM_API_KEY="other-key", LLM_MODEL="other-model")
    expected = config.load_settings()

    assert expected.ignored_llm_overrides
    assert "other" not in f"{expected.api_key} {expected.model}"
    assert expected.base_url != url


@pytest.mark.parametrize(("mode", "url"), [("GROQ", "https://proxy.example/v1")])
def test_a_proxy_override_never_receives_the_providers_key(env, mode, url):
    env(MODE=mode, LLM_BASE_URL=url, **ALL_PROVIDERS)

    settings = config.load_settings()

    assert (settings.base_url, settings.api_key) == (url, None)


def test_overrides_for_the_active_provider_apply(env):
    env(MODE="GROQ", LLM_BASE_URL=config.GROQ_URL, LLM_MODEL="openai/gpt-oss-20b", **ALL_PROVIDERS)

    settings = config.load_settings()

    assert (settings.api_key, settings.model) == ("groq-key", "openai/gpt-oss-20b")


def test_a_lone_llm_key_and_claude_model_do_not_reach_groq(env):
    env(MODE="GROQ", LLM_API_KEY="sk-ant-secret", LLM_MODEL="claude-haiku-4-5")

    settings = config.load_settings()

    assert (settings.api_key, settings.model) == (None, "openai/gpt-oss-120b")


def test_claude_mode_accepts_the_llm_variables(env):
    env(MODE="CLAUDE", LLM_API_KEY="old-key", LLM_MODEL="claude-sonnet-5-6")

    settings = config.load_settings()

    assert (settings.base_url, settings.api_key) == (config.CLAUDE_URL, "old-key")
    assert settings.model == "claude-sonnet-5-6"

    env(CLAUDE_API_KEY="claude-key", CLAUDE_MODEL="claude-haiku-4-5")
    settings = config.load_settings()

    assert (settings.api_key, settings.model) == ("claude-key", "claude-haiku-4-5")


def test_claude_key_is_not_sent_to_a_proxy_meant_for_another_key(env):
    env(MODE="CLAUDE", CLAUDE_API_KEY="claude-key", LLM_API_KEY="proxy-key")
    env(LLM_BASE_URL="https://proxy.example/v1")

    settings = config.load_settings()

    assert (settings.base_url, settings.api_key) == (config.CLAUDE_URL, "claude-key")


def test_a_missing_groq_key_never_falls_back_to_openais(env, monkeypatch):
    env(MODE="GROQ", OPENAI_API_KEY="sk-openai-secret")
    sent = []

    def handler(request):
        sent.append(request)
        message = {"role": "assistant", "content": "ok"}
        choice = {"index": 0, "finish_reason": "stop", "message": message}
        body = {"id": "1", "object": "chat.completion", "created": 0, "model": "m"}
        return httpx.Response(200, json=body | {"choices": [choice]})

    create_llm(http_client=httpx.Client(transport=httpx.MockTransport(handler))).chat(
        [{"role": "user", "content": "hi"}]
    )

    assert sent[0].url.host == "api.groq.com"
    assert sent[0].headers["authorization"] == "Bearer not-set"
    assert json.loads(sent[0].content)["max_tokens"] == 4000


def test_sandbox_backend_can_override_the_mode(env):
    env(MODE="CLAUDE", SANDBOX_BACKEND="Docker")

    assert sandbox_backend() == "docker"


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({}, ""),
        ({"ACCESS_TOKEN": "old"}, "old"),
        ({"APP_ACCESS_TOKEN": "new"}, "new"),
        ({"APP_ACCESS_TOKEN": "new", "ACCESS_TOKEN": "old"}, "new"),
        ({"APP_ACCESS_TOKEN": "", "ACCESS_TOKEN": "old"}, "old"),
    ],
)
def test_access_token_prefers_app_access_token(env, values, expected):
    env(**values)

    assert config.load_settings().access_token == expected


def test_settings_do_not_print_keys_or_tokens(env):
    env(MODE="CLAUDE", CLAUDE_API_KEY="claude-key", APP_ACCESS_TOKEN="app-token")

    text = repr(config.load_settings())

    assert "claude-key" not in text and "app-token" not in text
