# QA & Testing Strategy

## 1. Unit & Security Tests (Deterministic)

| Test ID | Target Module | Scenario | Expected Result |
| :--- | :--- | :--- | :--- |
| **UT-01** | Sandbox | Test triggers a real `ZeroDivisionError` | `exit_code != 0`, `timed_out == False`, traceback captured |
| **UT-02** | Sandbox | Infinite `while True` loop in test | Killed at 30s, `timed_out == True`, `exit_code == -1` |
| **UT-03** | Sandbox | Test tries `open("/workspace/file.py", "w")` | Fails with `Read-only file system` |
| **UT-04** | Sandbox | Test tries `urllib.request.urlopen(...)` | Fails immediately (`network_disabled=True`) |
| **UT-05** | Repo Tools | Agent passes `../../etc/passwd` to `read_file` | Blocked with `SecurityError` |

## 2. Agent Edge-Case Scenarios (Integration)
- **EC-01 (False Positive Guard):** Agent writes a test with a typo (`NameError` on its own variable). Verifier must reject it and force a retry instead of marking `REPRODUCED`.
- **EC-02 (Already Fixed / Invalid Bug):** Pass an issue that no longer exists on `HEAD`. Agent must exhaust retries cleanly and output `NOT_REPRODUCED`.
- **EC-03 (Context Overflow Guard):** Large file (>2,000 lines). `read_file` truncates cleanly with line numbers so 8GB RAM Ollama never runs out of context.

## 3. Benchmark Evaluation
- Run agent on **5–10 curated Python issues** (e.g., from SWE-bench Lite or small open-source repos like `requests` / `rich`).
- Track: **Reproduction Rate (%)**, **Average Iterations**, and **Peak RAM Usage** on MacBook Air M2.
