# System Architecture: Bug Reproducer Agent

## 1. High-Level Pipeline
[Input: Repo + Issue] 
       │
       ▼
[1. Workspace Manager] ──► Clones repo at base commit into temp dir
       │
       ▼
[2. LangGraph Agent Loop] (Max 6 iterations)
   ├── Node A: Analyze Issue & Plan Search
   ├── Node B: Explore Codebase (ripgrep + read_file)
   ├── Node C: Draft Minimal Repro Test (repro_test.py)
   ├── Node D: Execute in Docker Sandbox (read-only repo, network=none)
   └── Node E: Verify Output (Match traceback vs. issue description)
       │
       ├──► [If Syntax/Import Error or False Pass] ──► Loop back to Node B/C
       └──► [If Verified Failure OR Max Loops Reached]
                   │
                   ▼
[3. Report Generator] ──► Outputs structured JSON + Markdown summary + Langfuse trace

## 2. Tech Stack
- **Orchestration:** Python + LangGraph (stateful cyclic graph)
- **Model Serving:** Ollama / vLLM running open-weight coding model (e.g., Qwen2.5-Coder)
- **Structured Outputs:** Pydantic + Instructor
- **Sandboxing:** Python Docker SDK (`network_disabled=True`, memory limit `512m`, CPU quota, `timeout=30s`)
- **Observability:** Langfuse (self-hosted via Docker)

## 3. Agent Tool Contracts (Strict Scope)
1. `search_code(pattern: str, path: str = ".") -> list[Match]` (powered by `ripgrep`, capped at 30 results)
2. `read_file(file_path: str, start_line: int, end_line: int) -> str` (capped at 200 lines per call to protect context window)
3. `run_repro_test(test_code: str) -> ExecutionResult` (writes to `/sandbox/test_repro.py`, runs `pytest`, returns `exit_code`, `stdout`, `stderr`)

## 4. Directory Structure
├── docs/               # PRD.md, ARCHITECTURE.md, TASKS.md, TESTING.md
├── src/
│   ├── sandbox/        # Module 1: Docker runner & resource limits
│   ├── tools/          # Module 2: ripgrep search & safe file reader
│   ├── agent/          # Module 3: LangGraph state, nodes, and prompts
│   └── evaluator/      # Module 4: Traceback verifier & SWE-bench runner
└── tests/              # Unit tests for sandbox & tools
