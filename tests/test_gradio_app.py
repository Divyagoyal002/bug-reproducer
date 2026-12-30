"""The Gradio app with a mocked workspace and agent. No Docker, E2B or model needed."""

import importlib
import os
import re
import tomllib
from pathlib import Path
from types import SimpleNamespace

import gradio as gr
import pytest

import app
from src import main, service
from src.sandbox.workspace import Workspace
from src.schemas import AgentStatus

ROOT = Path(__file__).resolve().parents[1]
URL = "https://github.com/owner/repo"


@pytest.fixture
def agent_runs(monkeypatch, tmp_path):
    """Replace everything below the service layer and record what reached it."""
    calls = []

    def prepare(repo, commit):
        calls.append({"repo": repo, "commit": commit})
        return Workspace(path=tmp_path, short_sha="abc123", image="image:test")

    class FakeAgent:
        def __init__(self, *args, **kwargs):
            pass

        def run(self, repo_url, base_commit, issue):
            calls[-1]["issue"] = issue
            return SimpleNamespace(
                status=AgentStatus.REPRODUCED,
                verification_reason="ZeroDivisionError raised",
                current_test_code="def test_empty():\n    assert False",
                matched_traceback="E   ZeroDivisionError",
                iteration=1,
            )

    monkeypatch.setattr(main, "prepare_workspace", prepare)
    monkeypatch.setattr(main, "ReproAgent", FakeAgent)
    monkeypatch.setattr(main, "create_llm", lambda: None)
    return calls


def test_app_builds_the_form_and_outputs():
    assert isinstance(app.demo, gr.Blocks)
    labels = {c["props"].get("label") for c in app.demo.config["components"]}
    assert labels >= {
        "GitHub Repo URL",
        "Commit SHA (optional)",
        "Bug / Issue Description",
        "Status",
        "Summary",
        "Generated pytest Reproduction Test",
        "Matched Traceback",
    }


def test_handler_returns_the_report_fields(agent_runs):
    status, summary, test_code, traceback = app.reproduce_bug(f" {URL} ", "", "it crashes")

    assert status == "REPRODUCED"
    assert summary.startswith("ZeroDivisionError raised")
    assert "def test_empty" in test_code
    assert traceback == "E   ZeroDivisionError"
    assert agent_runs == [{"repo": URL, "commit": None, "issue": "it crashes"}]


@pytest.mark.parametrize(
    ("repo_url", "commit", "issue"),
    [("/etc", "", "x"), (URL, "--upload-pack=x", "x"), (URL, "", "  ")],
    ids=["local-path", "option-as-commit", "blank-issue"],
)
def test_handler_rejects_bad_input_without_running(agent_runs, repo_url, commit, issue):
    with pytest.raises(gr.Error):
        app.reproduce_bug(repo_url, commit, issue)

    assert agent_runs == []


def test_handler_refuses_a_second_run(agent_runs):
    with service._running, pytest.raises(gr.Error, match="Another reproduction"):
        app.reproduce_bug(URL, "", "x")

    assert agent_runs == []


@pytest.mark.parametrize(("space_id", "expected"), [("me/space", "e2b"), (None, None)])
def test_spaces_defaults_to_the_e2b_backend(monkeypatch, space_id, expected):
    # Set then delete, so monkeypatch restores the variable after the app sets it.
    monkeypatch.setenv("SANDBOX_BACKEND", "")
    monkeypatch.delenv("SANDBOX_BACKEND")
    monkeypatch.delenv("SPACE_ID", raising=False)
    if space_id:
        monkeypatch.setenv("SPACE_ID", space_id)

    importlib.reload(app)

    assert os.environ.get("SANDBOX_BACKEND") == expected


def test_requirements_txt_covers_every_pyproject_dependency():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    listed = (ROOT / "requirements.txt").read_text().splitlines()

    def names(lines):
        return {re.split(r"[<>=\[ ]", line)[0] for line in lines if line[:1].isalpha()}

    assert names(project["dependencies"]) <= names(listed)
