"""Data models defined in docs/schema.md."""

from enum import StrEnum

from pydantic import BaseModel, Field

MAX_ITERATIONS = 6


class AgentStatus(StrEnum):
    RUNNING = "RUNNING"
    REPRODUCED = "REPRODUCED"
    NOT_REPRODUCED = "NOT_REPRODUCED"
    ERROR = "ERROR"


class ReportStatus(StrEnum):
    """Terminal states only: a final report is never RUNNING."""

    REPRODUCED = "REPRODUCED"
    NOT_REPRODUCED = "NOT_REPRODUCED"
    ERROR = "ERROR"


class ExecutionResult(BaseModel):
    exit_code: int  # 0 = test passed (bug not triggered), -1 = timeout or sandbox error
    stdout: str  # last 4,000 chars
    stderr: str  # last 4,000 chars
    timed_out: bool
    duration_sec: float


class AgentState(BaseModel):
    repo_url: str
    base_commit: str
    issue_description: str
    iteration: int = Field(default=0, ge=0, le=MAX_ITERATIONS)
    search_history: list[str] = Field(default_factory=list)
    files_read: dict[str, str] = Field(default_factory=dict)
    current_test_code: str | None = None
    last_execution: ExecutionResult | None = None
    status: AgentStatus = AgentStatus.RUNNING
    verification_reason: str = ""


class ReproReport(BaseModel):
    status: ReportStatus
    repro_test_code: str | None = None
    matched_traceback: str | None = None
    iterations_used: int
    total_duration_sec: float
    summary: str
