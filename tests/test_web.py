"""The web service with a mocked workspace and agent. No Docker or model needed."""

import re
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from src import main, service, web
from src.sandbox.workspace import Workspace, WorkspaceError
from src.schemas import AgentStatus, ReproReport

client = TestClient(web.app)
ROOT = Path(__file__).resolve().parents[1]

REQUEST = {"repo_url": "https://github.com/owner/repo", "issue": "average([]) crashes"}


@pytest.fixture
def agent_runs(monkeypatch, tmp_path):
    """Replace everything below the web layer and record what reached it."""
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
                current_test_code="def test_empty():\n    assert average([]) == 0",
                matched_traceback="E   ZeroDivisionError",
                iteration=1,
                last_execution=None,
            )

    monkeypatch.setattr(main, "prepare_workspace", prepare)
    monkeypatch.setattr(main, "ReproAgent", FakeAgent)
    monkeypatch.setattr(main, "create_llm", lambda: None)
    return calls


def test_health():
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_index_serves_the_form():
    response = client.get("/")

    assert response.headers["content-type"].startswith("text/html")
    ids = ("repo_url", "commit", "issue", "status", "repro_test_code", "matched_traceback")
    for element in (*(f'id="{name}"' for name in ids), "Run Reproduction (⌘+Enter)"):
        assert element in response.text


def test_reproduce_returns_the_report(agent_runs):
    response = client.post("/api/reproduce", json=REQUEST | {"commit": "v1.2.0"})

    assert response.status_code == 200
    report = response.json()
    assert report["status"] == "REPRODUCED"
    assert report["iterations_used"] == 1
    assert "def test_empty" in report["repro_test_code"]
    assert report["matched_traceback"] == "E   ZeroDivisionError"
    assert agent_runs == [
        {"repo": REQUEST["repo_url"], "commit": "v1.2.0", "issue": REQUEST["issue"]}
    ]


@pytest.mark.parametrize("commit", [None, ""])
def test_blank_commit_means_head(agent_runs, commit):
    client.post("/api/reproduce", json=REQUEST | {"commit": commit})

    assert agent_runs[0]["commit"] is None


def test_issue_that_names_a_server_file_is_not_read(agent_runs, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("LLM_API_KEY=secret")

    client.post("/api/reproduce", json=REQUEST | {"issue": str(secret)})

    assert agent_runs[0]["issue"] == str(secret)


@pytest.mark.parametrize(
    "change",
    [
        {"repo_url": "/etc"},
        {"repo_url": "."},
        {"repo_url": "file:///etc"},
        {"repo_url": "git@github.com:owner/repo.git"},
        {"commit": "--upload-pack=x"},
        {"issue": ""},
    ],
    ids=["path", "cwd", "file-url", "ssh", "option-as-commit", "empty-issue"],
)
def test_unsafe_or_empty_input_is_rejected(agent_runs, change):
    response = client.post("/api/reproduce", json=REQUEST | change)

    assert response.status_code == 422
    assert agent_runs == []


def test_another_site_cannot_submit_a_plain_text_post(agent_runs):
    # Browsers send these cross-origin without asking the server first.
    response = client.post(
        "/api/reproduce",
        content='{"repo_url": "https://example.com/r", "issue": "x"}',
        headers={"Content-Type": "text/plain"},
    )

    assert response.status_code == 422
    assert agent_runs == []


def test_workspace_failure_is_an_error_report_without_the_home_path(monkeypatch):
    def fail(repo, commit):
        raise WorkspaceError(f"git clone failed in {main.Path.home()}/.bug-reproducer")

    monkeypatch.setattr(main, "prepare_workspace", fail)

    report = client.post("/api/reproduce", json=REQUEST).json()

    assert report["status"] == "ERROR"
    assert report["summary"] == "git clone failed in ~/.bug-reproducer"


def test_a_second_run_is_refused_while_one_is_in_progress(agent_runs):
    with service._running:
        response = client.post("/api/reproduce", json=REQUEST)

    assert response.status_code == 429
    assert agent_runs == []


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-Access-Token": ""}, {"X-Access-Token": "wrong"}, {"X-Access-Token": b"s3cr\xe9t"}],
    ids=["missing", "empty", "wrong", "non-ascii"],
)
def test_token_is_required_when_configured(monkeypatch, agent_runs, headers):
    monkeypatch.setenv("ACCESS_TOKEN", "s3cret")

    response = client.post("/api/reproduce", json=REQUEST, headers=headers)

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid or missing access token"}
    assert agent_runs == []


def test_valid_token_is_accepted(monkeypatch, agent_runs):
    monkeypatch.setenv("ACCESS_TOKEN", "s3cret")

    response = client.post("/api/reproduce", json=REQUEST, headers={"X-Access-Token": "s3cret"})

    assert response.status_code == 200
    assert len(agent_runs) == 1


def test_token_is_checked_before_the_body(monkeypatch):
    monkeypatch.setenv("ACCESS_TOKEN", "s3cret")

    assert client.post("/api/reproduce", json={}).status_code == 401


def test_health_and_the_page_need_no_token(monkeypatch):
    monkeypatch.setenv("ACCESS_TOKEN", "s3cret")

    assert client.get("/health").status_code == 200
    assert 'id="token" type="password"' in client.get("/").text


@pytest.mark.parametrize("view", ["playground", "history", "api", "architecture"])
def test_page_has_all_four_views(view):
    page = client.get("/").text

    assert f'data-view="{view}"' in page
    assert f'href="#{view}" data-nav="{view}"' in page


def test_page_has_the_workbench_actions():
    page = client.get("/").text

    for text in (
        "markupsafe 2.1.1 — Real Bug",
        "markupsafe 2.0.1 — Negative Check",
        "Copy Test",
        "Copy JSON",
        "Download report.md",
        "Load back into Playground",
        "Clear History",
        "sessionStorage",
        "localStorage",
    ):
        assert text in page
    assert not re.search(r"__(MAX_ATTEMPTS|WORKFLOW|SAMPLES)__", page)


@pytest.mark.parametrize("token", ["", "s3cret-access-token"])
def test_config_reports_settings_and_never_secrets(monkeypatch, token):
    secrets = {
        "LLM_API_KEY": "sk-llm-secret",
        "CLAUDE_API_KEY": "sk-claude-secret",
        "GROQ_API_KEY": "gsk-groq-secret",
        "E2B_API_KEY": "e2b-secret",
    }
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("MODE", "claude")
    monkeypatch.setenv("ACCESS_TOKEN", token)

    response = client.get("/api/config")

    assert response.status_code == 200  # needs no token
    assert response.json() == {
        "mode": "CLAUDE",
        "model": "claude-haiku-4-5",
        "sandbox_backend": "e2b",
        "auth_required": bool(token),
    }
    for secret in (*secrets.values(), *([token] if token else [])):
        assert secret not in response.text


def test_config_defaults_and_a_bad_backend(monkeypatch):
    assert client.get("/api/config").json() == {
        "mode": "LOCAL_LLM",
        "model": "qwen2.5-coder:7b",
        "sandbox_backend": "docker",
        "auth_required": False,
    }

    monkeypatch.setenv("SANDBOX_BACKEND", "nonsense")
    assert client.get("/api/config").json()["sandbox_backend"] == "invalid"


def test_reproduce_returns_the_last_run_output_without_the_home_path(monkeypatch):
    home = str(main.Path.home())
    last = SimpleNamespace(stdout=f"rootdir: {home}/repo", stderr=f"{home}/x failed")
    report = ReproReport(
        status="NOT_REPRODUCED", iterations_used=1, total_duration_sec=1, summary="no"
    )
    state = SimpleNamespace(last_execution=last)
    monkeypatch.setattr(service, "run_pipeline", lambda *args: (report, state))

    body = client.post("/api/reproduce", json=REQUEST).json()

    assert body["stdout"] == "rootdir: ~/repo"
    assert body["stderr"] == "~/x failed"


@pytest.mark.parametrize("name", ["real", "negative"])
def test_samples_are_accepted_by_the_api(agent_runs, name):
    response = client.post("/api/reproduce", json=web.SAMPLES[name])

    assert response.status_code == 200
    assert agent_runs[0]["commit"] == web.SAMPLES[name]["commit"]


def test_workflow_never_puts_issue_text_into_the_shell_script():
    workflow = yaml.safe_load(web.WORKFLOW_SNIPPET)
    step = workflow["jobs"]["reproduce"]["steps"][0]

    assert "${{" not in step["run"]
    assert step["env"]["ISSUE_TITLE"] == "${{ github.event.issue.title }}"
    assert step["env"]["ISSUE_BODY"] == "${{ github.event.issue.body }}"
    assert "X-Access-Token: $APP_ACCESS_TOKEN" in step["run"]


def test_requirements_txt_lists_every_runtime_dependency():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    listed = (ROOT / "requirements.txt").read_text().splitlines()

    def names(lines):
        found = (re.match(r"[A-Za-z0-9._-]+", line) for line in lines)
        return {match[0].lower().replace("_", "-") for match in found if match}

    assert names(project["dependencies"]) - names(listed) == set()
