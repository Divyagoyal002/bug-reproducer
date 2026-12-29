# Data & Tool Schemas: Bug Reproducer Agent

## 1. Agent State (`AgentState`)
Passed across every node in the LangGraph loop:
- `repo_url`: string (GitHub URL or local path)
- `base_commit`: string (Git commit SHA to checkout)
- `issue_description`: string (Raw GitHub issue title + body + stack trace)
- `iteration`: int (Starts at 0, max 6)
- `search_history`: list[string] (Queries already run to prevent duplicate searches)
- `files_read`: dict[string, string] (File path -> line-numbered snippet)
- `current_test_code`: string | null (Latest generated `test_repro.py`)
- `last_execution`: ExecutionResult | null
- `status`: enum (`RUNNING` | `REPRODUCED` | `NOT_REPRODUCED` | `ERROR`)
- `verification_reason`: string (Explanation from Verifier node)

## 2. Sandbox Execution Output (`ExecutionResult`)
- `exit_code`: int (`0` = test passed/bug not triggered, `!= 0` = failure, `-1` = timeout/sandbox error)
- `stdout`: string (Truncated to last 4,000 chars to protect 8GB RAM context budget)
- `stderr`: string (Truncated to last 4,000 chars)
- `timed_out`: bool
- `duration_sec`: float

## 3. Final Output Report (`ReproReport`)
Saved as `report.json` and `report.md`:
- `status`: enum (`REPRODUCED` | `NOT_REPRODUCED` | `ERROR`)
- `repro_test_code`: string | null
- `matched_traceback`: string | null
- `iterations_used`: int
- `total_duration_sec`: float
- `summary`: string (Human-readable root-cause & reproduction steps)
