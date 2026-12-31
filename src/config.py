"""Provider, sandbox and auth settings. `MODE` picks the provider.

The LLM_* variables override the chosen provider's settings. They are treated as one set that
belongs to whoever LLM_BASE_URL names, so switching MODE never sends one provider's key to another.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

load_dotenv()

MODES = ("LOCAL_LLM", "GROQ", "CLAUDE")
DEFAULT_MODE = "CLAUDE"

OLLAMA_URL = "http://localhost:11434/v1"
OLLAMA_MODEL = "qwen2.5-coder:7b"
GROQ_URL = "https://api.groq.com/openai/v1"
GROQ_MODEL = "openai/gpt-oss-120b"
CLAUDE_URL = "https://api.anthropic.com/v1/"
CLAUDE_MODEL = "claude-haiku-4-5"


@dataclass(frozen=True)
class Settings:
    mode: str
    base_url: str
    api_key: str | None = field(repr=False)  # keys and tokens stay out of logs
    model: str
    sandbox_backend: str  # validated by src.sandbox.factory
    access_token: str = field(repr=False)
    ignored_llm_overrides: bool  # LLM_* belongs to a provider other than MODE's


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _owner(url: str) -> str | None:
    """The mode whose provider serves `url`, or None for a proxy or unknown server."""
    if not url:
        return None
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host == "anthropic.com" or host.endswith(".anthropic.com"):
        return "CLAUDE"
    if host == "groq.com" or host.endswith(".groq.com"):
        return "GROQ"
    # LOCAL_LLM is the mode for any OpenAI-compatible server, including OpenAI's own.
    if parts.port == 11434 or host == "api.openai.com":
        return "LOCAL_LLM"
    return None


def _groq_url(url: str) -> str:
    """`https://groq.com` is the website; the API is elsewhere."""
    parts = urlsplit(url)
    if parts.hostname in ("groq.com", "www.groq.com", "api.groq.com") and parts.path in ("", "/"):
        return GROQ_URL
    return url


def current_mode() -> str:
    mode = (_env("MODE") or DEFAULT_MODE).upper()
    if mode not in MODES:
        raise ValueError(f"MODE must be one of {', '.join(MODES)}, not {mode!r}")
    return mode


def load_settings() -> Settings:
    """Read the environment as it is now. Raises ValueError for an unknown MODE."""
    mode = current_mode()
    llm_url, llm_key, llm_model = _env("LLM_BASE_URL"), _env("LLM_API_KEY"), _env("LLM_MODEL")
    owner = _owner(llm_url)
    ignored = owner not in (None, mode)
    if ignored:
        llm_url = llm_key = llm_model = ""

    if mode == "CLAUDE":
        api_key = _env("CLAUDE_API_KEY")
        # CLAUDE_API_KEY is not sent to a proxy that came with its own LLM_API_KEY.
        if api_key and llm_key and owner is None:
            llm_url = ""
        base_url = _env("CLAUDE_BASE_URL") or llm_url or CLAUDE_URL
        api_key = api_key or llm_key
        model = _env("CLAUDE_MODEL") or llm_model or CLAUDE_MODEL
        backend = "e2b"
    else:
        local = mode == "LOCAL_LLM"
        prefix = "OLLAMA" if local else "GROQ"
        own_key = _env(f"{prefix}_API_KEY") or ("ollama" if local else "")
        if llm_url:
            base_url = llm_url
            api_key = llm_key or (own_key if owner == mode else "")
        else:
            # LLM_API_KEY without its URL is usually the Claude key, so it is not used here.
            base_url = _env(f"{prefix}_BASE_URL") or (OLLAMA_URL if local else GROQ_URL)
            api_key = own_key
            if llm_model.startswith("claude-"):
                llm_model = ""
        if not local:
            base_url = _groq_url(base_url)
        model = llm_model or _env(f"{prefix}_MODEL") or (OLLAMA_MODEL if local else GROQ_MODEL)
        backend = "docker" if local else "e2b"

    return Settings(
        mode=mode,
        base_url=base_url,
        api_key=api_key or None,
        model=model,
        sandbox_backend=(_env("SANDBOX_BACKEND") or backend).lower(),
        access_token=_env("APP_ACCESS_TOKEN") or _env("ACCESS_TOKEN"),
        ignored_llm_overrides=ignored,
    )


DEFAULT_DAILY_RUN_LIMIT = 5


@dataclass(frozen=True)
class AuthSettings:
    client_id: str
    client_secret: str = field(repr=False)
    public_url: str  # where users reach the app; empty means "as the request says"
    database_url: str = field(repr=False)  # postgres://..., which holds a password
    database_path: str  # SQLite, used when there is no database_url
    daily_run_limit: int  # runs per signed-in user per UTC day

    @property
    def database(self) -> str:
        return self.database_url or self.database_path

    @property
    def enabled(self) -> bool:
        return bool(self.client_id)


def load_auth_settings() -> AuthSettings:
    """Google sign-in settings. Raises ValueError rather than leave a half-set-up app open."""
    client_id, client_secret = _env("GOOGLE_CLIENT_ID"), _env("GOOGLE_CLIENT_SECRET")
    if bool(client_id) != bool(client_secret):
        raise ValueError("Set both GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET, or neither")
    limit = _env("DAILY_RUN_LIMIT") or str(DEFAULT_DAILY_RUN_LIMIT)
    if not limit.isdecimal():
        raise ValueError(f"DAILY_RUN_LIMIT must be a whole number, not {limit!r}")
    database_url = _env("DATABASE_URL")
    if client_id and database_url and not database_url.startswith(("postgres://", "postgresql://")):
        raise ValueError("DATABASE_URL must start with postgres:// or postgresql://")
    return AuthSettings(
        client_id=client_id,
        client_secret=client_secret,
        public_url=(_env("PUBLIC_URL") or _env("RENDER_EXTERNAL_URL")).rstrip("/"),
        database_url=database_url,
        database_path=_env("DATABASE_PATH") or str(Path.home() / ".bug-reproducer" / "app.db"),
        daily_run_limit=int(limit),
    )
