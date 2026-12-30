# System Architecture: Bug Reproducer Agent

## 1. High-Level Pipeline
[Input: Repo + Issue] 
       │
       ▼
[1. Workspace Manager] ──► Clones repo at base commit into ~/.bug-reproducer/workspaces/<repo_name>_<short_sha>
       │                   Builds/caches repro-repo:<short_sha> with dependencies installed (network ON)
       │
       ▼
[2. LangGraph Agent Loop] (Max 6 iterations)
   ├── Node A: Analyze Issue & Plan Search
   ├── Node B: Explore Codebase (ripgrep + read_file)
   ├── Node C: Draft Minimal Repro Test (repro_test.py)
   ├── Node D: Execute in Docker Sandbox (repro-repo image, read-only repo, network=none)
   └── Node E: Verify Output (Match traceback vs. issue description)
       │
       ├──► [If Test/Collection Error or False Pass] ──► Loop back to Node B/C
       └──► [If Verified Failure OR Max Loops Reached]
                   │
                   ▼
[3. Report Generator] ──► Outputs structured JSON + Markdown summary

## 2. Tech Stack
- **Orchestration:** Python + LangGraph (stateful cyclic graph)
- **Model Serving:** Ollama / vLLM running open-weight coding model (e.g., Qwen2.5-Coder). Start Ollama with `OLLAMA_CONTEXT_LENGTH=8192`: its default on an 8 GB machine is smaller than the prompt budget and truncates silently.
- **LLM Client:** `openai` Python client against any OpenAI-compatible endpoint (`LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`)
- **Structured Outputs:** Pydantic + the endpoint's JSON-schema `response_format`
- **Sandboxing:** Python Docker SDK (`network_disabled=True`, memory limit `512m`, CPU quota, `timeout=30s`)
- **Observability:** Langfuse (self-hosted via Docker), deferred: not part of v1.0 milestones 1-2

## 3. Agent Tool Contracts (Strict Scope)
1. `search_code(pattern: str, path: str = ".") -> list[Match]` (powered by `ripgrep`, capped at 30 results)
2. `read_file(file_path: str, start_line: int, end_line: int) -> str` (capped at 150 lines per call to protect context window)
3. `run_repro_test(test_code: str) -> ExecutionResult` (writes to `/sandbox/test_repro.py`, runs `pytest --rootdir=/workspace` with the repo's `conftest.py` files loaded as plugins, returns `exit_code`, `stdout`, `stderr`)

## 4. Verification Gate
1. **Deterministic:** reject `timed_out`, exit codes `0`, `2`, `3`, `4`, `5`, sandbox errors, and errors raised by the test file itself (`NameError`, import or syntax errors, missing fixtures).
2. **LLM:** for remaining failures, a structured verdict on whether the traceback in `stdout`/`stderr` matches the issue.

## 5. Directory Structure
├── docs/               # PRD.md, ARCHITECTURE.md, TASKS.md, TESTING.md
├── src/
│   ├── sandbox/        # Module 1: Docker runner & resource limits
│   ├── tools/          # Module 2: ripgrep search & safe file reader
│   ├── agent/          # Module 3: LangGraph state, nodes, and prompts
│   └── evaluator/      # Module 4: Traceback verifier (SWE-bench runner: not yet built)
└── tests/              # Unit and end-to-end tests
