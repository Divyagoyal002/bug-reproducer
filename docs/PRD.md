# PRD: Autonomous Bug Reproducer Agent (v1.0)

## 1. Problem Statement
Developers spend significant manual effort cloning repositories, setting up environments, and writing minimal failing test cases to verify reported issues before fixing them.

## 2. Goal & Success Criteria
Build an autonomous, sandboxed agent that accepts a GitHub repository path/URL and an issue description, generates a minimal reproduction test, executes it safely, and outputs a verified reproduction report.
- **Target Accuracy:** Reproduce ≥ 60% of valid bugs on a 10-issue SWE-bench Lite subset.
- **Safety:** Zero host filesystem mutations; zero unauthorized network calls during test execution.
- **Predictability:** Every run terminates within 6 reasoning loops or 3 minutes total wall-clock time.

## 3. Scope (v1.0)
### In-Scope
- Python repositories using `pytest` or `unittest`.
- Single-container execution (no multi-service Docker Compose setups in v1).
- Structured JSON + Markdown output report containing the reproduction script, terminal logs, and verification status.

### Out-of-Scope (v2+)
- Automatically generating bug fixes or opening GitHub Pull Requests.
- Bugs requiring external paid APIs, GPUs, or live databases.
- Multi-language support (JS/TS, Go, Java).

## 4. Functional Requirements
- **FR-1 (Repo Ingestion):** Clone target repo at a specific commit SHA into an isolated workspace.
- **FR-2 (Code Exploration):** Provide agent read-only tools to search symbols/strings and read specific file line ranges.
- **FR-3 (Test Generation & Execution):** Write a standalone reproduction test file and execute it inside a Docker sandbox.
- **FR-4 (Self-Correction Loop):** If the test passes (bug not triggered) or fails due to a syntax/import error in the agent's own test, iterate up to 6 times.
- **FR-5 (Verification Gate):** Confirm the captured `stderr`/traceback aligns with the reported issue before marking status as `REPRODUCED`.
