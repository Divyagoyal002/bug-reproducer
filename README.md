# Autonomous Bug Reproducer Agent

An autonomous, sandboxed AI engineering agent that accepts a Python repository and a bug report/issue description, explores the codebase using read-only tools, drafts a minimal failing `pytest` test case, executes it inside an isolated Docker container, and verifies that the captured traceback matches the reported bug.

## Architecture & Workflow

```text
[Repo + Issue] ──► [Workspace & Cached Image Builder]
                          │
                          ▼
               [LangGraph Agent Loop] (max 6 iterations)
                 ├── 1. Search & Read Code (ripgrep + 150-line windowed reader)
                 ├── 2. Draft Minimal Reproduction Test (test_repro.py)
                 ├── 3. Run in Offline Docker Sandbox (network=none, ro repo, 30s timeout)
                 └── 4. Two-Stage Verifier (exit-code gate + LLM traceback check)
                          │
                          ▼
               [report.json + report.md]
```

### Key Guardrails
- **Isolated Execution:** Target repositories are mounted read-only (`/workspace`) inside non-root Docker containers with `network_disabled=True`, memory/CPU caps, and a hard 30-second timeout.
- **Cloud Backend:** With `SANDBOX_BACKEND=e2b`, tests run in a throwaway [E2B](https://e2b.dev) sandbox instead, with internet access turned off after dependencies are installed.
- **Per-Repo Dependency Caching:** Builds and caches a lightweight Docker image (`repro-repo:<commit_sha>`) with repository dependencies installed once, then executes all agent test runs offline.
- **False-Positive Prevention:** Rejects timeouts and `pytest` collection/syntax exit codes (`0, 2, 3, 4, 5`) deterministically before running an LLM verification pass against both `stdout` and `stderr`.
- **8 GB RAM Friendly:** Bounded file reads (150 lines/call), truncated execution logs (4,000 chars), and a native Anthropic client for Claude alongside an OpenAI-compatible one (`Ollama`, `vLLM`, or hosted endpoints).

## Quickstart

### 1. Prerequisites
- Python 3.11+
- Docker (or lightweight [Colima](https://github.com) on macOS: `colima start --cpu 2 --memory 1.5`), or an E2B API key in place of Docker
- [Ollama](https://ollama.com) (or an Anthropic Claude account, or any OpenAI-compatible LLM server)

```bash
python -m venv venv
source venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

### 2. Pick a provider with `MODE`
One `.env` file holds all three provider blocks, and `MODE` (not case-sensitive) switches between them. Any other value is an error. Variables already set in your shell take precedence over `.env`, which is git-ignored: keep real keys there and never in `.env.example`.

| `MODE` | Model served by | Settings (default) | Tests run in |
| --- | --- | --- | --- |
| `CLAUDE` (default) | Anthropic | `CLAUDE_BASE_URL`, `CLAUDE_API_KEY`, `CLAUDE_MODEL` (`claude-haiku-4-5`) | E2B |
| `GROQ` | Groq | `GROQ_BASE_URL`, `GROQ_API_KEY`, `GROQ_MODEL` (`openai/gpt-oss-120b`) | E2B |
| `LOCAL_LLM` | Ollama | `OLLAMA_BASE_URL`, `OLLAMA_API_KEY` (`ollama`), `OLLAMA_MODEL` (`qwen2.5-coder:7b`) | Docker |

With `CLAUDE` or `GROQ`, issue text and the code the agent reads are sent to that provider.

- **Ollama:** pull the model first with `ollama pull qwen2.5-coder:7b`.
- **Claude without a key in `.env`:** leave `CLAUDE_API_KEY` and `LLM_API_KEY` empty and run `ant auth login`, or set `ANTHROPIC_API_KEY` ([ant CLI](https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart)).
- **Groq:** `qwen/qwen3-32b` was shut down on July 17, 2026 ([Groq deprecations](https://console.groq.com/docs/deprecations)). `GROQ_BASE_URL=https://groq.com` is corrected to the API address.

**Overrides.** `LLM_BASE_URL`, `LLM_API_KEY` and `LLM_MODEL` override the active provider, and in `CLAUDE` mode they fill in for any unset `CLAUDE_*` value. So that one provider's key is never sent to another:
- If `LLM_BASE_URL` points at a different provider than `MODE`, all three are ignored and a warning is logged.
- Outside `CLAUDE` mode, `LLM_API_KEY` is used only together with `LLM_BASE_URL`.

**Other OpenAI-compatible servers** (OpenAI, vLLM and similar): use `MODE=LOCAL_LLM` with `LLM_BASE_URL` set to the server's `/v1` URL, plus `LLM_MODEL` and `LLM_API_KEY`. Set `SANDBOX_BACKEND` too if you don't have Docker.

**Where tests run:** `MODE` sets the default in the table above. `SANDBOX_BACKEND` overrides it.

| `SANDBOX_BACKEND` | Tests run in | Needs |
| --- | --- | --- |
| `docker` | A local, offline container | A Docker daemon |
| `e2b` | A throwaway E2B cloud sandbox | `E2B_API_KEY` |

With `e2b`, the repository's files (not `.git` or `.env*`) are uploaded to E2B. Each attempt uses a new sandbox and reinstalls dependencies, which counts against the agent's time budget, so repositories with heavy dependencies can run out of time. E2B's Python version can differ from the Docker image's 3.11.

### 3. Run on an Issue
```bash
python -m src.main \
  --repo https://github.com \
  --commit <commit_sha> \
  --issue "Description or path/to/issue.txt" \
  --out ./output_report
```

### 4. Run the Web App
```bash
uvicorn src.web:app --host 0.0.0.0 --port 8000
```
Open <http://localhost:8000> for the playground. It reads the same `.env` as the CLI.

| Endpoint | Purpose |
| --- | --- |
| `GET /` | Web workbench with four pages: Playground, Run History (kept in your browser), API & Webhooks (cURL, Python and GitHub Actions snippets) and Architecture |
| `GET /api/config` | Returns `mode`, `model`, `sandbox_backend` and `auth_required`. No token needed and no secrets |
| `POST /api/reproduce` | Takes `{"repo_url", "commit", "issue"}`, returns the report as JSON, plus `run_id`, `steps` and the last test run's `stdout` and `stderr` |
| `POST /api/reproduce/stream` | Same request and token. Returns JSON lines while the run goes on: `step`, `log` and `ping` events, then `result` or `error`. The playground uses this |
| `GET /health` | Returns `{"status": "ok"}` |

```bash
curl http://localhost:8000/api/reproduce \
  -H "Content-Type: application/json" \
  -H "X-Access-Token: $APP_ACCESS_TOKEN" \
  -d '{"repo_url": "https://github.com/owner/repo", "commit": null, "issue": "..."}'
```

`repo_url` must start with `https://`, and `issue` is always treated as text, never as a file path.

#### Run steps and logs
The playground lists each step of a run as it happens (set up, check out, plan, explore, write, run, verify), like a CI job. Click a step to read its log. `!` marks a step that did not succeed but did not stop the run, such as a rejected test.

The CLI and the web server write the same events to stderr with a time, level and run ID:

```text
2026-01-01 12:00:00,000 INFO [3f9a1c2e] src.runlog: step started: Check out repository
2026-01-01 12:00:02,100 INFO [3f9a1c2e] src.runlog: step success: Check out repository (2.10s)
```

A failed run is logged at `ERROR`, and an unexpected exception includes its traceback. Keys, tokens and credentials in URLs are masked, but logs and step output still contain the issue's repository URL, generated tests and test output.

**Before you expose it**
- **Set `APP_ACCESS_TOKEN` on any public deployment** (`ACCESS_TOKEN` also works if it is unset). `POST /api/reproduce` then requires it in the `X-Access-Token` header, and the page has a field for it. Without it, anyone who can reach the service can spend your LLM and E2B credits. `/health` and the page itself stay open. Generate a long ASCII token with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. For local use, pass `--host 127.0.0.1`.
- **With the `docker` backend,** installing a repository's dependencies runs its code on your machine during `docker build`, **with network access**. Don't expose that setup publicly. The `e2b` backend installs inside E2B instead. With `docker`, also run the server as a non-root user.
- **One run at a time**, with others refused with HTTP 429. Use a single worker process, because the limit is per process.
- **Requests stay open for the whole run**, which can take minutes. Raise any proxy timeout to match.
- **Disk use grows** with checkouts in `~/.bug-reproducer/workspaces` (and `repro-repo` images with Docker).

### Sign-in with Google (optional)
Set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` to require a Google account in the playground. Without them, nothing changes.

**Create the credentials** in the [Google Auth Platform](https://console.cloud.google.com/auth/overview):
1. Click **Get started**, enter the app's name and your email, and choose the **External** audience. Then, under **Audience**, click **Publish app** so that anyone can sign in.
2. Under **Clients**, click **Create client** and choose **Web application**. Copy the secret straight away: Google shows it only once.
3. Add each address you use as an **Authorized redirect URI**, for example `http://localhost:8000/auth/callback` and `https://your-app.onrender.com/auth/callback`. It must match the address in your browser exactly (`localhost` and `127.0.0.1` differ).

Signed-out visitors see only the sign-in page. **Accounts.** The first sign-in asks whether you are an individual or a team. A team owner invites people by their Google email. **No email is sent**: the invitation appears when that address signs in, and the person chooses whether to join. Team members see each other's runs.

**Limits.** Anyone with a Google account can sign up and spend your LLM and E2B quota, up to `DAILY_RUN_LIMIT` runs per user per UTC day (default 5). Every started run counts, including failed ones. There is no limit across all users. `APP_ACCESS_TOKEN` still works for scripts and webhooks, without a daily limit.

**Storage.** Accounts, teams, run history (issue text, test code and logs) and daily counts go to Postgres when `DATABASE_URL` is set, and otherwise to a SQLite file, `DATABASE_PATH` (default `~/.bug-reproducer/app.db`).

Use Postgres for any deployment: a host with a temporary disk, such as Render, **erases a SQLite file on every redeploy**, including the daily counts.

1. Create a database, for example at [Neon](https://neon.com), and copy its connection string.
2. Set `DATABASE_URL` to it, in `.env` locally and in your host's environment variables. It holds a password, so keep it out of git.
3. Check it, which also creates the tables:

```bash
python -m src.store
```

The two stores are separate: nothing is copied from SQLite to Postgres.

### Deploy with Docker (e.g. Render)
The root [`Dockerfile`](./Dockerfile) serves the web app on `$PORT` (default 7860) with `MODE=CLAUDE` and `SANDBOX_BACKEND=e2b`, so the host needs no Docker daemon for running tests.

1. Create a web service from this repository using the Docker runtime.
2. Set `E2B_API_KEY`, `APP_ACCESS_TOKEN` and `CLAUDE_API_KEY`. To use Groq instead, set `MODE=GROQ` and `GROQ_API_KEY`. A local Ollama URL will not work from the cloud.
3. Set the health check path to `/health`.

### 5. Run Test Suite
```bash
pytest
ruff check .
```

## Project Documentation
All engineering specifications, schemas, task tracking, and QA benchmarks live in [`/docs`](./docs):
- [`docs/PRD.md`](./docs/PRD.md) — Product requirements & scope
- [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md) — System design & tool contracts
- [`docs/SCHEMA.md`](./docs/SCHEMA.md) — Pydantic state & report schemas
- [`docs/TASKS.md`](./docs/TASKS.md) — Milestone tracking
- [`docs/TESTING.md`](./docs/TESTING.md) — Deterministic, security & integration QA plan
