---
title: Bug Reproducer
sdk: gradio
sdk_version: 6.34.0
app_file: app.py
python_version: "3.12"
---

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

### 2. Configure the LLM
The CLI loads `.env` automatically. Variables already set in your shell take precedence. Set all three variables together, so one provider's key is never sent to another. `.env` is git-ignored, so keep real API keys there and never in `.env.example`.

**Local Ollama (default):** pull the model first with `ollama pull qwen2.5-coder:7b`.
```bash
LLM_BASE_URL=http://localhost:11434/v1
LLM_API_KEY=ollama
LLM_MODEL=qwen2.5-coder:7b
```

**Anthropic Claude:** no Ollama needed. A model name starting with `claude-` selects the native Anthropic client. Issue text and the code the agent reads are sent to Anthropic.
```bash
LLM_BASE_URL=https://api.anthropic.com/v1/
LLM_API_KEY=your-anthropic-api-key
LLM_MODEL=claude-haiku-4-5      # or claude-sonnet-5-6
```
`claude-sonnet-4-5` was retired on the Claude API on November 30, 2026; use `claude-sonnet-5-6` instead. To sign in without putting a key in `.env`, remove the `LLM_API_KEY` line and run:
```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

**Hosted OpenAI:** no Ollama needed. Issue text and the code the agent reads are sent to OpenAI.
```bash
LLM_BASE_URL=https://api.openai.com/v1
LLM_API_KEY=your-openai-api-key
LLM_MODEL=gpt-4o-mini
```

**Other OpenAI-compatible endpoints** (vLLM and similar): set `LLM_BASE_URL` to the server's `/v1` URL, `LLM_MODEL` to a model it serves, and `LLM_API_KEY` to whatever it expects.

**Where tests run:** set `SANDBOX_BACKEND` to choose.

| `SANDBOX_BACKEND` | Tests run in | Needs |
| --- | --- | --- |
| `docker` (default) | A local, offline container | A Docker daemon |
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
**Gradio** (also the Hugging Face Spaces entrypoint):
```bash
python app.py
```
Open <http://localhost:7860>. It reads the same `.env` as the CLI. The form takes a repository URL, an optional commit and the issue, and shows the status, summary, reproduction test and matched traceback.

**FastAPI**, if you want a plain HTTP API:
```bash
uvicorn src.web:app --host 0.0.0.0 --port 8000
```
Open <http://localhost:8000> for the form. It reads the same `.env` as the CLI.

| Endpoint | Purpose |
| --- | --- |
| `GET /` | Single-page form showing `status`, `repro_test_code` and `matched_traceback` |
| `POST /api/reproduce` | Takes `{"repo_url", "commit", "issue"}`, returns the report as JSON |
| `GET /health` | Returns `{"status": "ok"}` |

```bash
curl http://localhost:8000/api/reproduce \
  -H "Content-Type: application/json" \
  -H "X-Access-Token: $APP_ACCESS_TOKEN" \
  -d '{"repo_url": "https://github.com/owner/repo", "commit": null, "issue": "..."}'
```

`repo_url` must start with `https://`, and `issue` is always treated as text, never as a file path.

**Before you expose it**
- **Set `APP_ACCESS_TOKEN` on any public deployment.** `POST /api/reproduce` then requires it in the `X-Access-Token` header, and the form has a field for it. Without it, anyone who can reach the service can spend your LLM and E2B credits. `/health` and the page itself stay open. Generate a long ASCII token with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. This protects the FastAPI app only, **not the Gradio app (`app.py`)**. For local use, pass `--host 127.0.0.1`.
- **With the `docker` backend,** installing a repository's dependencies runs its code on your machine during `docker build`, **with network access**. Don't expose that setup publicly. The `e2b` backend installs inside E2B instead. With `docker`, also run the server as a non-root user.
- **One run at a time**, with others refused with HTTP 429. Use a single worker process, because the limit is per process.
- **Requests stay open for the whole run**, which can take minutes. Raise any proxy timeout to match.
- **Disk use grows** with checkouts in `~/.bug-reproducer/workspaces` (and `repro-repo` images with Docker).

### Deploy to Hugging Face Spaces + E2B
The front matter at the top of this file configures a **Gradio** Space that runs [`app.py`](./app.py). `requirements.txt` and `packages.txt` are installed automatically. On Spaces, tests run in E2B unless `SANDBOX_BACKEND` says otherwise.

**Hardware and cost** (from the [Spaces overview](https://huggingface.co/docs/hub/spaces-overview) and [ZeroGPU docs](https://huggingface.co/docs/hub/spaces-zerogpu)):
- **CPU Basic** hardware needs a PRO plan to create a Gradio Space.
- **ZeroGPU** is free for up to 2 Spaces, with a verified email and an account older than 30 days. **This app does not start on ZeroGPU as written:** ZeroGPU stops at startup unless some function is marked `@spaces.GPU`, and this app does no GPU work.

E2B and your LLM provider bill separately; check their current free allowances.

1. Create a Space with the **Gradio** SDK. Make it **private** unless you want anyone to be able to spend your credits.
2. In the Space's settings, add the **secrets** `E2B_API_KEY` and `LLM_API_KEY`, and the **variables** `LLM_BASE_URL` and `LLM_MODEL`. A local Ollama URL will not work from the cloud.
3. Push this repository to the Space. The first push replaces the Space's starter commit, hence `--force`:
   ```bash
   git remote add space https://huggingface.co/spaces/<user>/<space>
   git push --force space main
   ```

**Other container hosts:** the root [`Dockerfile`](./Dockerfile) serves the FastAPI app on `$PORT` (default 7860) with `SANDBOX_BACKEND=e2b`.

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
