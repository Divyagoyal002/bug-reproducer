# Implementation Roadmap & Tasks

## Phase 0: Environment & Docs (Current)
- [x] Finalize `PRD.md` and `ARCHITECTURE.md`
- [x] Finalize `SCHEMA.md`, `TASKS.md`, and `TESTING.md`
- [ ] Install Colima (`colima start --cpu 2 --memory 2`) for lightweight Docker on M2 8GB
- [ ] Pull `qwen2.5-coder:7b` in Ollama and verify OpenAI-compatible local endpoint

## Phase 1: Module 1 — Docker Sandbox Runner
- [ ] Create `Dockerfile.sandbox` (`python:3.11-slim` + `pytest`)
- [ ] Implement `src/sandbox/runner.py` (`network_disabled=True`, `mem_limit="512m"`, read-only repo mount, 30s timeout)
- [ ] Run unit tests in `tests/test_sandbox.py` and review with AI

## Phase 2: Module 2 — Read-Only Repo Tools
- [ ] Implement `search_code(pattern, path)` using `ripgrep` (cap at 30 hits)
- [ ] Implement `read_file(path, start_line, end_line)` (cap at 150 lines per call for 8GB context safety)
- [ ] Write unit tests for path traversal protection (`../` blocked) and truncation

## Phase 3: Module 3 — LangGraph Agent Loop
- [ ] Define `AgentState` and tool-calling bindings for `qwen2.5-coder:7b`
- [ ] Build graph nodes: `plan_search` -> `explore_code` -> `write_repro` -> `run_sandbox` -> `verify_repro`
- [ ] Enforce hard cap (`iteration >= 6`) and loop-detection guardrails

## Phase 4: Module 4 — Verifier & CLI Runner
- [ ] Implement `Verifier` check (validates `exit_code != 0` AND traceback matches issue, rejecting `SyntaxError`/`ImportError` in agent's own test)
- [ ] Build CLI entrypoint (`python -m src.main --repo ... --issue ...`) generating `report.md`
- [ ] Run benchmark evaluation from `TESTING.md`
