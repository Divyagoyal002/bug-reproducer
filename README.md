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
- **Per-Repo Dependency Caching:** Builds and caches a lightweight Docker image (`repro-repo:<commit_sha>`) with repository dependencies installed once, then executes all agent test runs offline.
- **False-Positive Prevention:** Rejects timeouts and `pytest` collection/syntax exit codes (`0, 2, 4, 5`) deterministically before running an LLM verification pass against both `stdout` and `stderr`.
- **8 GB RAM Friendly:** Bounded file reads (150 lines/call), truncated execution logs (4,000 chars), and OpenAI-compatible client configuration (`Ollama`, `vLLM`, or hosted endpoints).

## Quickstart

### 1. Prerequisites
- Python 3.11+
- Docker (or lightweight [Colima](https://github.com) on macOS: `colima start --cpu 2 --memory 1.5`)
- [Ollama](https://ollama.com) (or any OpenAI-compatible LLM server)

```bash
python -m venv venv
source venv/bin/activate
pip install -e ".[dev]"
ollama pull qwen2.5-coder:7b
```

### 2. Run on an Issue
```bash
python -m src.main \
  --repo https://github.com \
  --commit <commit_sha> \
  --issue "Description or path/to/issue.txt" \
  --out ./output_report
```

### 3. Run Test Suite (94 Tests)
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
