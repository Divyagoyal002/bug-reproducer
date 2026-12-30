"""CLI: python -m src.main --repo <url|path> --issue <text|file> [--commit SHA]"""

import argparse
import logging
import sys
import time
from pathlib import Path

from src.agent.graph import MAX_RUN_SECONDS, GraphState, ReproAgent
from src.agent.llm import LLM, create_llm
from src.config import load_settings
from src.sandbox.factory import get_sandbox, sandbox_backend
from src.sandbox.workspace import Workspace, WorkspaceError, checkout, prepare_workspace
from src.schemas import ReportStatus, ReproReport

EXIT_CODES = {ReportStatus.REPRODUCED: 0, ReportStatus.NOT_REPRODUCED: 1, ReportStatus.ERROR: 2}


def load_issue(value: str) -> str:
    """`value` is a path to a file, or the issue text itself."""
    try:
        path = Path(value).expanduser()
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace")
    except OSError:  # e.g. text too long to be a file name
        pass
    return value


def build_report(state: GraphState, workspace: Workspace, duration: float) -> ReproReport:
    status = ReportStatus(state.status.value)
    lines = [state.verification_reason]
    if status == ReportStatus.REPRODUCED:
        lines.append(
            f"To reproduce: save the test as test_repro.py and run it with pytest against "
            f"{workspace.path} (image {workspace.image})."
        )
    return ReproReport(
        status=status,
        repro_test_code=state.current_test_code,
        matched_traceback=state.matched_traceback,
        iterations_used=state.iteration,
        total_duration_sec=round(duration, 2),
        summary="\n".join(lines),
    )


def _block(title: str, text: str | None, language: str = "") -> str:
    # ~~~~ so that ``` inside the content cannot end the block early.
    return f"## {title}\n\n~~~~{language}\n{text.rstrip()}\n~~~~\n\n" if text else ""


def render_markdown(report: ReproReport, state: GraphState | None) -> str:
    text = (
        f"# Reproduction report: {report.status.value}\n\n"
        f"- Attempts: {report.iterations_used}\n"
        f"- Duration: {report.total_duration_sec}s\n\n"
        f"## Summary\n\n{report.summary}\n\n"
    )
    title = "Reproduction test" if report.status == ReportStatus.REPRODUCED else "Last test tried"
    text += _block(title, report.repro_test_code, "python")
    text += _block("Matched traceback", report.matched_traceback)
    if state and state.last_execution:
        result = state.last_execution
        text += f"Last run: exit code {result.exit_code}, timed out: {result.timed_out}\n\n"
        text += _block("stdout", result.stdout) + _block("stderr", result.stderr)
    return text


def write_report(out: Path, report: ReproReport, state: GraphState | None) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
    (out / "report.md").write_text(render_markdown(report, state), encoding="utf-8")


def run_pipeline(
    repo: str,
    commit: str | None,
    issue: str,
    llm: LLM | None = None,
    max_seconds: float = MAX_RUN_SECONDS,
) -> tuple[ReproReport, GraphState | None]:
    """Workspace, then agent loop. `issue` is the text itself and is never read as a path."""
    started = time.monotonic()
    try:
        if sandbox_backend() == "e2b":
            # Dependencies are installed in the cloud sandbox, so no Docker image is built.
            path, short_sha = checkout(repo, commit)
            workspace = Workspace(path=path, short_sha=short_sha, image="e2b")
        else:
            workspace = prepare_workspace(repo, commit)
        agent = ReproAgent(
            llm or create_llm(),
            get_sandbox(image=workspace.image),
            workspace.path,
            max_seconds=max_seconds,
        )
        state = agent.run(repo, workspace.short_sha, issue)
    except WorkspaceError as exc:
        report = ReproReport(
            status=ReportStatus.ERROR,
            iterations_used=0,
            total_duration_sec=round(time.monotonic() - started, 2),
            summary=str(exc),
        )
        return report, None
    return build_report(state, workspace, time.monotonic() - started), state


def main(argv: list[str] | None = None, llm: LLM | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.main", description="Reproduce a bug.")
    parser.add_argument("--repo", required=True, help="git URL or local directory")
    parser.add_argument("--commit", help="commit to check out (default: HEAD)")
    parser.add_argument("--issue", required=True, help="issue text, or a path to a file")
    parser.add_argument("--out", type=Path, default=Path("reports"), help="report directory")
    parser.add_argument(
        "--max-seconds",
        type=float,
        default=MAX_RUN_SECONDS,
        help="time budget for the agent loop, excluding clone and image build",
    )
    args = parser.parse_args(argv)
    try:
        load_settings()
    except ValueError as exc:
        parser.error(str(exc))
    logging.basicConfig(format="%(message)s", level=logging.WARNING)
    logging.getLogger("src").setLevel(logging.INFO)

    print("Preparing workspace...", file=sys.stderr)
    report, state = run_pipeline(
        args.repo, args.commit, load_issue(args.issue), llm, args.max_seconds
    )

    write_report(args.out, report, state)
    print(f"{report.status.value}: {report.summary}")
    print(f"Report: {args.out / 'report.md'}")
    return EXIT_CODES[report.status]


if __name__ == "__main__":
    sys.exit(main())
