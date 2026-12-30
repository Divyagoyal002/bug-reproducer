"""Gradio front end and Hugging Face Spaces entrypoint: python app.py"""

import os

import gradio as gr
from pydantic import ValidationError

from src.service import Busy, ReproduceRequest, run_request

# Spaces has no Docker daemon, so tests run in E2B there unless configured otherwise.
if os.environ.get("SPACE_ID"):
    os.environ.setdefault("SANDBOX_BACKEND", "e2b")

FIELD_NAMES = {"repo_url": "GitHub Repo URL", "commit": "Commit SHA", "issue": "Issue"}


def reproduce_bug(repo_url: str, commit: str, issue: str) -> tuple[str, str, str, str]:
    """Returns status, summary, reproduction test and matched traceback."""
    try:
        request = ReproduceRequest(
            repo_url=(repo_url or "").strip(),
            commit=(commit or "").strip() or None,
            issue=(issue or "").strip(),
        )
    except ValidationError as exc:
        fields = ", ".join(FIELD_NAMES[error["loc"][0]] for error in exc.errors())
        raise gr.Error(f"Check: {fields}. The repo URL must start with https://.") from exc
    try:
        report = run_request(request)
    except Busy as exc:
        raise gr.Error(str(exc)) from exc
    return (
        report.status.value,
        report.summary,
        report.repro_test_code or "",
        report.matched_traceback or "",
    )


with gr.Blocks(title="Bug Reproducer") as demo:
    gr.Markdown(
        "# Bug Reproducer\nGive a Python repository and a bug description "
        "to get a failing pytest test."
    )
    repo_url = gr.Textbox(label="GitHub Repo URL", placeholder="https://github.com/owner/repo")
    commit = gr.Textbox(label="Commit SHA (optional)", placeholder="Defaults to HEAD")
    issue = gr.Textbox(label="Bug / Issue Description", lines=8, max_length=20_000)
    button = gr.Button("Reproduce Bug", variant="primary")

    # Textbox and Code show plain text, so content from untrusted repos is never rendered.
    status = gr.Textbox(label="Status", interactive=False)
    summary = gr.Textbox(label="Summary", lines=3, interactive=False)
    test_code = gr.Code(label="Generated pytest Reproduction Test", language="python")
    traceback = gr.Code(label="Matched Traceback", language=None)

    button.click(
        reproduce_bug,
        inputs=[repo_url, commit, issue],
        outputs=[status, summary, test_code, traceback],
        api_name="reproduce",
    )

if __name__ == "__main__":
    demo.launch()
