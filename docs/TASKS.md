# Implementation Roadmap & Tasks

## Phase 0: Environment & Docs
- [x] Finalize `PRD.md` and `ARCHITECTURE.md`
- [x] Finalize `SCHEMA.md`, `TASKS.md`, and `TESTING.md`
- [x] Install Colima (`colima start --cpu 2 --memory 2`) for lightweight Docker on M2 8GB
- [x] Pull `qwen2.5-coder:7b` in Ollama and verify OpenAI-compatible local endpoint

## Review Decisions (after Milestone 1)
- [x] `read_file` limit is 150 lines everywhere
- [x] Cloned workspaces live under `~/.bug-reproducer/workspaces/`
- [x] Per repo/commit image `repro-repo:<short_sha>` installs dependencies with network; test runs are offline
- [x] Runner sets `--rootdir=/workspace` and loads repo `conftest.py` files with `-p` (`-o rootdir=` has no effect in pytest)
- [x] Verifier checks `stdout` and `stderr`, and rejects exit codes `2`, `4`, `5` (plus `3`)

## Phase 1: Module 1 — Docker Sandbox Runner
- [x] Create `Dockerfile.sandbox` (`python:3.11-slim` + `pytest`)
- [x] Implement `src/sandbox/runner.py` (`network_disabled=True`, `mem_limit="512m"`, read-only repo mount, 30s timeout)
- [x] Run unit tests in `tests/test_sandbox.py` and review with AI

## Phase 2: Module 2 — Read-Only Repo Tools
- [x] Implement `search_code(pattern, path)` using `ripgrep` (cap at 30 hits)
- [x] Implement `read_file(path, start_line, end_line)` (cap at 150 lines per call for 8GB context safety)
- [x] Write unit tests for path traversal protection (`../` blocked) and truncation

## Phase 3: Module 3 — LangGraph Agent Loop
- [x] Define `AgentState` and tool-calling bindings for `qwen2.5-coder:7b`
- [x] Build graph nodes: `plan_and_search` -> `explore_code` -> `write_repro` -> `run_sandbox` -> `verify_repro`
- [x] Enforce hard cap (`iteration >= 6`) and loop-detection guardrails

## Phase 4: Module 4 — Verifier & CLI Runner
- [x] Implement `Verifier` check (validates `exit_code != 0` AND traceback matches issue, rejecting `SyntaxError`/`ImportError` in agent's own test)
- [x] Implement `src/sandbox/workspace.py` (clone + cached repo image)
- [x] Build CLI entrypoint (`python -m src.main --repo ... --issue ...`) generating `report.md`
- [ ] Run one end-to-end reproduction with the real `qwen2.5-coder:7b` (mocked-LLM tests pass)
- [ ] Run benchmark evaluation from `TESTING.md`
