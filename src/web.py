"""Web UI and API over the pipeline: uvicorn src.web:app --host 127.0.0.1 --port 8000

Set APP_ACCESS_TOKEN before exposing it: without it, anyone can start a run.
"""

import hmac
import json

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel

from src.config import load_settings
from src.runlog import setup_logging
from src.sandbox.factory import sandbox_backend
from src.schemas import MAX_ITERATIONS
from src.service import Busy, ReproduceRequest, RunResponse, run_request, stream_request

setup_logging()
# A bad MODE or SANDBOX_BACKEND should stop the server at startup, not every request.
load_settings()
sandbox_backend()

app = FastAPI(title="Bug Reproducer")


class AppConfig(BaseModel):
    """What the page may show about the server. It is public, so never add secrets here."""

    mode: str
    model: str
    sandbox_backend: str
    auth_required: bool


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/config")
def config() -> AppConfig:
    try:
        backend = sandbox_backend()
    except ValueError:
        backend = "invalid"
    settings = load_settings()
    return AppConfig(
        mode=settings.mode,
        model=settings.model,
        sandbox_backend=backend,
        auth_required=bool(settings.access_token),
    )


def require_token(x_access_token: str = Header(default="")) -> None:
    """No-op unless an access token is set. A dependency, so it runs before body validation."""
    expected = load_settings().access_token
    # Compare bytes: compare_digest rejects non-ASCII strings. Headers arrive latin-1 decoded.
    if expected and not hmac.compare_digest(x_access_token.encode("latin-1"), expected.encode()):
        raise HTTPException(status_code=401, detail="Invalid or missing access token")


# A plain `def`, so FastAPI runs it in a thread and /health stays responsive.
@app.post("/api/reproduce", dependencies=[Depends(require_token)])
def reproduce(request: ReproduceRequest) -> RunResponse:
    try:
        return run_request(request)
    except Busy as exc:
        raise HTTPException(429, str(exc)) from exc


@app.post("/api/reproduce/stream", dependencies=[Depends(require_token)])
def reproduce_stream(request: ReproduceRequest) -> StreamingResponse:
    """The same run as JSON lines: "step", "log" and "ping" events, then "result" or "error"."""
    try:
        lines = stream_request(request)
    except Busy as exc:
        raise HTTPException(429, str(exc)) from exc
    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    return StreamingResponse(lines, media_type="application/x-ndjson", headers=headers)


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return PAGE


# One-click presets for the form.
SAMPLES = {
    "real": {
        "repo_url": "https://github.com/pallets/markupsafe",
        "commit": "2.1.1",
        "issue": """\
Markup.striptags() breaks when a quoted attribute value contains '>'.

    from markupsafe import Markup
    Markup('<a title="a > b">link</a>').striptags()

Expected: 'link'
Actual: part of the attribute is left in the result.
""",
    },
    "negative": {
        "repo_url": "https://github.com/pallets/markupsafe",
        "commit": "2.0.1",
        "issue": """\
Markup.striptags() leaves tags or comments behind when they span several lines.

    from markupsafe import Markup
    Markup("<p\\nclass='x'>Hello</p> <!-- a\\ncomment -->World").striptags()

Expected: 'Hello World'
Actual: the multi-line tag or comment is still in the output.
""",
    },
}

# The browser replaces __ORIGIN__ with the page's address, and the __TARGET__ line with
# the Playground's repository and commit (or nothing).
# Issue text is written by strangers. It reaches the script only through environment
# variables: a ${{ ... }} expression inside `run` would be executed as shell code.
WORKFLOW_SNIPPET = r"""# .github/workflows/bug-repro.yml
name: Reproduce bug reports

on:
  issues:
    types: [labeled]   # also fires when an issue is opened with the label

permissions:
  issues: write

jobs:
  reproduce:
    if: github.event.label.name == 'bug'
    runs-on: ubuntu-latest
    timeout-minutes: 30
    steps:
      - name: Reproduce the bug and comment the result
        env:
          REPRO_URL: __ORIGIN__
          APP_ACCESS_TOKEN: ${{ secrets.REPRO_ACCESS_TOKEN }}
          GH_TOKEN: ${{ github.token }}
          # Untrusted text: keep it in env, never paste it into the script.
          ISSUE_TITLE: ${{ github.event.issue.title }}
          ISSUE_BODY: ${{ github.event.issue.body }}
          ISSUE_NUMBER: ${{ github.event.issue.number }}
          # __TARGET__
        run: |
          jq -n --arg repo "${TARGET_REPO:-$GITHUB_SERVER_URL/$GITHUB_REPOSITORY}" \
            --arg commit "${TARGET_COMMIT-$GITHUB_SHA}" \
            --arg title "$ISSUE_TITLE" --arg body "$ISSUE_BODY" \
            '{repo_url: $repo, commit: $commit, issue: ($title + "\n" + $body)[0:20000]}' |
          curl --fail-with-body -sS --retry 3 --retry-delay 60 --max-time 900 \
            -X POST "$REPRO_URL/api/reproduce" \
            -H "Content-Type: application/json" \
            -H "X-Access-Token: $APP_ACCESS_TOKEN" \
            --data-binary @- -o report.json
          jq -r '"**Reproduction: \(.status)**\n\n~~~~text\n\(.summary)\n~~~~",
            (if .status == "REPRODUCED"
             then "\n~~~~python\n\(.repro_test_code)\n~~~~" else empty end)' \
            report.json > comment.md
          gh issue comment "$ISSUE_NUMBER" --repo "$GITHUB_REPOSITORY" --body-file comment.md
"""

# Report text comes from untrusted repositories, so the script only ever sets textContent.
_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:,">
<title>Autonomous Bug Reproducer</title>
<style>
  /* Paper and pine: warm neutrals, one green accent. */
  :root {
    color-scheme: light;
    --bg: #f7f5f0; --panel: #fffdf9; --field: #fff; --line: #e7e2d7; --line-hi: #d5cec0;
    --text: #1c1b18; --muted: #5f5b52; --accent: #1f5c45; --on-accent: #fff;
    --emerald: #1a7f4b; --amber: #8f5b00; --rose: #a8322a;
    --rail: #efeae0; --rail-on: #e2dccd; --code-bg: #f2eee5;
    --syn-comment: #6b665c; --syn-keyword: #1f5c45; --syn-name: #1d4e89;
    --syn-string: #8a4b12; --syn-number: #a8322a;
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  }
  * { box-sizing: border-box; }
  [hidden] { display: none !important; }
  body { margin: 0; background: var(--bg); color: var(--text);
         font: 14px/1.55 system-ui, -apple-system, sans-serif; }
  h1 { margin: 0; font-size: 1.25rem; }
  h2 { margin: 0 0 .75rem; font-size: .95rem; }
  h3 { margin: 0; font-size: .8rem; color: var(--muted); text-transform: uppercase;
       letter-spacing: .05em; }
  a { color: var(--accent); }
  code { font-family: var(--mono); font-size: .9em; }

  .shell { display: grid; grid-template-columns: 212px minmax(0, 1fr); min-height: 100vh; }
  .rail { position: sticky; top: 0; height: 100vh; display: flex; flex-direction: column;
          gap: .25rem; padding: 1rem .75rem; background: var(--rail);
          border-right: 1px solid var(--line); }
  .brand { padding: 0 .5rem 1rem; }
  .brand strong { display: block; font-size: .95rem; line-height: 1.3; }
  .brand span { color: var(--muted); font-size: .72rem; }
  .rail a { padding: .5rem .65rem; border-radius: 8px; color: var(--muted);
            text-decoration: none; white-space: nowrap; }
  .rail a:hover { color: var(--text); background: var(--rail-on); }
  .rail a[aria-current="page"] { color: var(--text); background: var(--rail-on);
                                 box-shadow: inset 2px 0 0 var(--accent); }
  .rail a.busy::after { content: " \25CF"; color: var(--amber); }
  main { min-width: 0; padding: 1.25rem; }
  .view { max-width: 1500px; margin: 0 auto; }
  .view-head { margin-bottom: 1rem; }
  .view-head p { margin: .2rem 0 0; color: var(--muted); }
  .panel { min-width: 0; padding: 1rem; background: var(--panel); border: 1px solid var(--line);
           border-radius: 12px; }
  .panel + .panel { margin-top: 1rem; }

  button { padding: .45rem .8rem; border: 1px solid var(--line-hi); border-radius: 8px;
           background: transparent; color: var(--text); font: inherit; cursor: pointer; }
  button:hover:not(:disabled) { border-color: var(--accent); }
  button:disabled { cursor: not-allowed; opacity: .5; }
  button.primary { width: 100%; margin-top: 1rem; border-color: var(--accent);
                   background: var(--accent); color: var(--on-accent); font-weight: 600; }
  button.small { padding: .15rem .6rem; font-size: .78rem; }
  button.danger:hover:not(:disabled) { border-color: var(--rose); color: var(--rose); }
  :focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  label { display: block; margin: .8rem 0 .25rem; font-weight: 600; font-size: .8rem; }
  input, textarea { width: 100%; padding: .5rem .65rem; border: 1px solid var(--line);
                    border-radius: 8px; background: var(--field); color: var(--text);
                    font: 13px/1.5 var(--mono); }
  input:focus, textarea:focus { border-color: var(--accent); }
  textarea { resize: vertical; }
  pre { margin: .4rem 0 0; padding: .8rem; overflow: auto; max-height: 28rem;
        background: var(--code-bg); border: 1px solid var(--line); border-radius: 8px;
        font: 12.5px/1.6 var(--mono); }
  .muted { color: var(--muted); }
  .note { margin: .5rem 0 0; color: var(--muted); font-size: .78rem; }
  .row { display: flex; flex-wrap: wrap; gap: .5rem; align-items: center;
         justify-content: space-between; margin-top: .9rem; }
  .pills { display: flex; flex-wrap: wrap; gap: .4rem; align-items: center; }
  .pill, .badge { display: inline-block; padding: .1rem .6rem; border: 1px solid var(--line-hi);
                  border-radius: 99px; font-size: .75rem; color: var(--muted);
                  overflow-wrap: anywhere; }
  .badge { border-color: currentColor; font-weight: 700; white-space: nowrap; }
  .REPRODUCED, .good { color: var(--emerald); }
  .NOT_REPRODUCED, .warn { color: var(--amber); }
  .ERROR { color: var(--rose); }

  .workbench { display: grid; gap: 1rem; align-items: start;
               grid-template-columns: minmax(0, 1fr) 232px minmax(0, 1.25fr); }
  .workbench .panel + .panel { margin-top: 0; }
  .presets { display: flex; flex-wrap: wrap; gap: .4rem; }
  .presets button { font-size: .78rem; }
  dl { margin: 0; }
  aside > label:first-child { margin-top: 0; }
  dt { margin-top: .7rem; color: var(--muted); font-size: .75rem; }
  dd { margin: .2rem 0 0; }
  .timer { font: 600 2rem/1.2 var(--mono); }
  .steps { margin: .75rem 0; }
  .steps:empty { display: none; }
  .step { border: 1px solid var(--line); border-radius: 8px; background: var(--field); }
  .step + .step { margin-top: .35rem; }
  .step summary { display: flex; gap: .6rem; align-items: center; padding: .45rem .7rem;
                  cursor: pointer; list-style: none; }
  .step summary::-webkit-details-marker { display: none; }
  .step summary::before { content: "\25B8"; color: var(--muted); }
  .step[open] summary::before { content: "\25BE"; }
  .step-icon { width: 1.1rem; text-align: center; font-weight: 700; }
  .step-name { flex: 1; min-width: 0; overflow-wrap: anywhere; }
  .step-time { color: var(--muted); font: .75rem var(--mono); }
  .step.success .step-icon { color: var(--emerald); }
  .step.warning .step-icon { color: var(--amber); }
  .step.failure .step-icon { color: var(--rose); }
  .step.running .step-icon { color: var(--amber); animation: pulse 1s infinite alternate; }
  .step pre:empty { display: none; }
  .step pre { margin: 0; max-height: 18rem; border: 0; border-top: 1px solid var(--line);
              border-radius: 0 0 8px 8px; white-space: pre-wrap; overflow-wrap: anywhere; }
  @keyframes pulse { to { opacity: .25; } }
  .tabs { display: flex; flex-wrap: wrap; gap: .25rem; border-bottom: 1px solid var(--line); }
  .tabs button { border: 0; border-bottom: 2px solid transparent; border-radius: 0;
                 color: var(--muted); }
  .tabs button[aria-selected="true"] { color: var(--text); border-bottom-color: var(--accent); }
  #summary { white-space: pre-wrap; overflow-wrap: anywhere; }
  #error { color: var(--rose); overflow-wrap: anywhere; }
  .tok-comment { color: var(--syn-comment); font-style: italic; }
  .tok-string { color: var(--syn-string); }
  .tok-keyword { color: var(--syn-keyword); }
  .tok-name { color: var(--syn-name); }
  .tok-number, .tok-decorator { color: var(--syn-number); }

  .stats { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 1rem;
           margin-bottom: 1rem; }
  .stats .panel { margin: 0; }
  .stats strong { display: block; font: 600 1.6rem/1.3 var(--mono); }
  .scroll { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: .85rem; }
  th, td { padding: .55rem .6rem; border-bottom: 1px solid var(--line); text-align: left;
           vertical-align: top; }
  th { color: var(--muted); font-size: .75rem; font-weight: 600; text-transform: uppercase; }
  #history-body tr { cursor: pointer; }
  #history-body tr:hover { background: var(--line); }
  td.repo { font-family: var(--mono); overflow-wrap: anywhere; min-width: 14rem; }
  td button { border: 0; padding: 0; text-align: left; }

  .backdrop { position: fixed; inset: 0; background: #1c1b1866; z-index: 2; }
  .drawer { position: fixed; z-index: 3; top: 0; right: 0; bottom: 0; width: min(640px, 100%);
            overflow-y: auto; padding: 0 1.25rem 2rem; background: var(--panel);
            border-left: 1px solid var(--line); transform: translateX(100%);
            visibility: hidden; transition: transform .2s ease, visibility .2s; }
  .drawer.open { transform: none; visibility: visible; }
  .drawer-head { position: sticky; top: 0; display: flex; justify-content: space-between;
                 align-items: center; padding: .9rem 0; background: var(--panel); }
  .drawer-head h2 { margin: 0; }

  .flow { display: flex; margin: 0; padding: 0; list-style: none; text-align: center; }
  .flow li { flex: 1; position: relative; padding: .7rem .5rem; background: var(--field);
             border: 1px solid var(--line-hi); border-radius: 10px; font-size: .82rem; }
  .flow li + li { margin-left: 1.6rem; }
  .flow li + li::before { content: "\2192"; position: absolute; left: -1.25rem; top: 50%;
                          transform: translateY(-50%); color: var(--accent); }
  .cards { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 1rem;
           margin: 1rem 0; }
  .cards .panel { margin: 0; }
  .cards p { margin: 0; color: var(--muted); }

  @media (prefers-reduced-motion: reduce) {
    .drawer, .step.running .step-icon { transition: none; animation: none; }
  }
  @media (max-width: 1240px) {
    .workbench { grid-template-columns: minmax(0, 1fr) 240px; }
    .inspector { grid-column: 1 / -1; }
    .flow { flex-direction: column; }
    .flow li + li { margin: 1.5rem 0 0; }
    .flow li + li::before { content: "\2193"; left: 50%; top: -1.35rem;
                            transform: translateX(-50%); }
  }
  @media (max-width: 780px) {
    .shell { display: block; }
    .rail { z-index: 1; height: auto; flex-direction: row; align-items: center;
            overflow-x: auto; padding: .5rem; border-right: 0;
            border-bottom: 1px solid var(--line); }
    .brand { display: none; }
    .rail a { flex: 1 0 auto; padding: .45rem .3rem; text-align: center; font-size: .78rem; }
    .rail a[aria-current="page"] { box-shadow: inset 0 -2px 0 var(--accent); }
    main { padding: .75rem; }
    .workbench, .cards { grid-template-columns: minmax(0, 1fr); }
    .stats { gap: .5rem; }
    .stats .panel { padding: .6rem; }
  }
</style>
</head>
<body>
<div class="shell" id="shell">
<nav class="rail" aria-label="Pages">
  <div class="brand">
    <strong>Autonomous Bug Reproducer</strong>
    <span>Playground + Webhook API</span>
  </div>
  <a href="#playground" data-nav="playground">Playground</a>
  <a href="#history" data-nav="history">Run History</a>
  <a href="#api" data-nav="api">API &amp; Webhooks</a>
  <a href="#architecture" data-nav="architecture">Architecture</a>
</nav>

<main>

<section class="view" data-view="playground">
  <div class="view-head">
    <div class="pills">
      <h1>Playground</h1>
      <span class="pill" id="config-mode" hidden></span>
    </div>
    <p>Turn a bug report into a verified, failing pytest.</p>
  </div>
  <div class="workbench">
    <form id="form" class="panel">
      <h2>Target &amp; prompt</h2>
      <div class="presets">
        <button type="button" data-sample="real">markupsafe 2.1.1 — Real Bug</button>
        <button type="button" data-sample="negative">markupsafe 2.0.1 — Negative Check</button>
      </div>
      <label for="repo_url">Repository URL</label>
      <input id="repo_url" type="url" required pattern="https://.+" maxlength="500"
             placeholder="https://github.com/owner/repo">
      <label for="commit">Commit SHA, tag or branch (optional)</label>
      <input id="commit" maxlength="100" placeholder="Defaults to HEAD">
      <label for="issue">Issue description</label>
      <textarea id="issue" rows="14" required maxlength="20000"
                placeholder="What happens, what you expected, and any traceback"></textarea>
      <button id="submit" class="primary" title="Cmd+Enter or Ctrl+Enter">
        Run Reproduction (⌘+Enter)
      </button>
    </form>

    <aside class="panel" aria-label="Access and guardrails">
      <label for="token">Access Token</label>
      <input id="token" type="password" autocomplete="off" form="form" placeholder="X-Access-Token">
      <p class="note"><span class="badge" id="auth-badge">checking auth…</span></p>
      <p class="note">Kept in this tab only (sessionStorage).</p>
      <dl>
        <dt>Max Attempts</dt><dd><span class="pill">__MAX_ATTEMPTS__</span></dd>
        <dt>Sandbox Timeout</dt><dd><span class="pill">30s</span></dd>
        <dt>Network</dt><dd><span class="pill">Offline</span></dd>
      </dl>
      <p class="note">Guardrails are fixed on the server. The network is off while a test runs.</p>
    </aside>

    <div class="panel inspector" aria-live="polite">
      <h2>Output inspector</h2>
      <p id="empty" class="muted">
        Pick a sample or describe a bug, then run the reproduction.
      </p>
      <div id="progress" hidden>
        <div class="timer" id="timer" aria-live="off">0.0s</div>
      </div>
      <div id="steps" class="steps" aria-live="off" aria-label="Run steps"></div>
      <p id="error" role="alert" hidden></p>

      <div id="result" hidden>
        <div class="tabs" role="tablist" aria-label="Result">
          <button type="button" role="tab" id="tab-report" aria-controls="panel-report">
            Report</button>
          <button type="button" role="tab" id="tab-test" aria-controls="panel-test">
            Test Code</button>
          <button type="button" role="tab" id="tab-logs" aria-controls="panel-logs">
            Traceback &amp; Logs</button>
          <button type="button" role="tab" id="tab-json" aria-controls="panel-json">
            Raw JSON</button>
        </div>
        <div role="tabpanel" id="panel-report" aria-labelledby="tab-report">
          <div class="row">
            <div class="pills">
              <span id="status" class="badge"></span>
              <span class="pill" id="attempts"></span>
              <span class="pill" id="duration"></span>
            </div>
            <button type="button" id="download">Download report.md</button>
          </div>
          <p id="summary"></p>
        </div>
        <div role="tabpanel" id="panel-test" aria-labelledby="tab-test">
          <div class="row">
            <h3 id="test-title">test_repro.py</h3>
            <button type="button" class="small" data-copy="repro_test_code">Copy Test</button>
          </div>
          <pre id="repro_test_code"></pre>
        </div>
        <div role="tabpanel" id="panel-logs" aria-labelledby="tab-logs">
          <div class="row"><h3>Matched traceback</h3></div>
          <pre id="matched_traceback"></pre>
          <div class="row"><h3>stdout (last run)</h3></div>
          <pre id="stdout"></pre>
          <div class="row"><h3>stderr (last run)</h3></div>
          <pre id="stderr"></pre>
        </div>
        <div role="tabpanel" id="panel-json" aria-labelledby="tab-json">
          <div class="row">
            <h3>ReproReport</h3>
            <button type="button" class="small" data-copy="raw-json">Copy JSON</button>
          </div>
          <pre id="raw-json"></pre>
        </div>
      </div>
    </div>
  </div>
</section>

<section class="view" data-view="history" hidden>
  <div class="view-head">
    <h1>Run History</h1>
    <p>The last 25 playground runs, stored in this browser only. Access tokens are not saved.</p>
  </div>
  <div class="stats">
    <div class="panel"><h3>Total Runs</h3><strong id="stat-total">0</strong></div>
    <div class="panel"><h3>Reproduced</h3><strong id="stat-reproduced" class="good">0</strong></div>
    <div class="panel"><h3>Avg Duration</h3><strong id="stat-duration">—</strong></div>
  </div>
  <div class="panel">
    <div class="row" style="margin-top: 0">
      <h2 style="margin: 0">Traces</h2>
      <button type="button" class="small danger" id="clear-history">Clear History</button>
    </div>
    <p class="muted" id="history-empty">No runs yet. Completed playground runs appear here.</p>
    <div class="scroll" id="history-table">
      <table>
        <thead>
          <tr><th>Timestamp</th><th>Repo + Commit</th><th>Status</th><th>Attempts</th>
            <th>Duration</th></tr>
        </thead>
        <tbody id="history-body"></tbody>
      </table>
    </div>
  </div>
</section>

<section class="view" data-view="api" hidden>
  <div class="view-head">
    <h1>API &amp; Webhooks</h1>
    <p id="sync-note"></p>
  </div>
  <div class="panel">
    <h2>Why This Exists (Zero-Touch Triage)</h2>
    <p class="muted">The playground is for trying it out. In production nobody needs to type a
      bug description: a machine calls <code>POST /api/reproduce</code> when something breaks,
      such as a CI job on a <code>bug</code> label or a relay for Sentry and Datadog alerts. An
      AI coding agent can then start from a failing test instead of a guess.</p>
    <p class="note">Don't point a raw webhook at this API. It expects its own JSON and token
      header, and a run can take minutes, so put a CI job or a small relay in between.</p>
  </div>
  <div class="panel">
    <h2>Copy-Paste Integration Snippets</h2>
    <p class="note warn" id="local-note" hidden>This page is on a local address, which GitHub's
      runners cannot reach. Deploy first, or replace the URL.</p>
    <div class="tabs" role="tablist" aria-label="Language">
      <button type="button" role="tab" id="tab-curl" aria-controls="panel-curl">cURL</button>
      <button type="button" role="tab" id="tab-python" aria-controls="panel-python">
        Python (requests)</button>
      <button type="button" role="tab" id="tab-actions" aria-controls="panel-actions">
        GitHub Actions</button>
    </div>
    <div role="tabpanel" id="panel-curl" aria-labelledby="tab-curl">
      <div class="row">
        <h3>POST /api/reproduce</h3>
        <button type="button" class="small" data-copy="curl-snippet">Copy</button>
      </div>
      <pre id="curl-snippet"></pre>
    </div>
    <div role="tabpanel" id="panel-python" aria-labelledby="tab-python">
      <div class="row">
        <h3>reproduce.py</h3>
        <button type="button" class="small" data-copy="python-snippet">Copy</button>
      </div>
      <pre id="python-snippet"></pre>
    </div>
    <div role="tabpanel" id="panel-actions" aria-labelledby="tab-actions">
      <div class="row">
        <h3>.github/workflows/bug-repro.yml</h3>
        <button type="button" class="small" data-copy="workflow-snippet">Copy</button>
      </div>
      <pre id="workflow-snippet"></pre>
      <p class="note">The issue title and body come from the GitHub event, through
        <code>env:</code>. Add the token as the repository secret
        <code>REPRO_ACCESS_TOKEN</code>. Only public repositories can be cloned. Each run spends
        LLM and sandbox credits, so check who can apply the label, including through issue
        templates.</p>
    </div>
  </div>
  <div class="panel scroll">
    <h2>Endpoints</h2>
    <table>
      <thead><tr><th>Endpoint</th><th>Auth</th><th>Returns</th></tr></thead>
      <tbody>
        <tr><td><code>GET /health</code></td><td>None</td>
          <td><code>{"status": "ok"}</code></td></tr>
        <tr><td><code>GET /api/config</code></td><td>None</td>
          <td><code>{"mode", "model", "sandbox_backend", "auth_required"}</code></td></tr>
        <tr><td><code>POST /api/reproduce</code></td>
          <td><code>X-Access-Token</code>, if the server sets one</td>
          <td>The report below. 401 bad token, 422 bad input, 429 a run is in progress.</td></tr>
        <tr><td><code>POST /api/reproduce/stream</code></td>
          <td><code>X-Access-Token</code>, if the server sets one</td>
          <td>The same run as JSON lines: each step and log line as it happens, then the
            report</td></tr>
      </tbody>
    </table>
  </div>
  <div class="panel scroll">
    <h2>JSON schema</h2>
    <table>
      <thead><tr><th>Request field</th><th>Type</th><th>Rules</th></tr></thead>
      <tbody>
        <tr><td><code>repo_url</code></td><td>string</td>
          <td><code>https://</code> only, at most 500 characters</td></tr>
        <tr><td><code>commit</code></td><td>string or null</td>
          <td>SHA, tag or branch. Empty means HEAD.</td></tr>
        <tr><td><code>issue</code></td><td>string</td><td>1 to 20,000 characters</td></tr>
      </tbody>
    </table>
    <table style="margin-top: 1rem">
      <thead><tr><th>Response field</th><th>Type</th><th>Meaning</th></tr></thead>
      <tbody>
        <tr><td><code>status</code></td><td>string</td>
          <td><code>REPRODUCED</code>, <code>NOT_REPRODUCED</code> or <code>ERROR</code></td></tr>
        <tr><td><code>repro_test_code</code></td><td>string or null</td>
          <td>The test, or the last one tried</td></tr>
        <tr><td><code>matched_traceback</code></td><td>string or null</td>
          <td>Set when reproduced</td></tr>
        <tr><td><code>iterations_used</code></td><td>integer</td><td>Tests written</td></tr>
        <tr><td><code>total_duration_sec</code></td><td>number</td><td>Wall-clock time</td></tr>
        <tr><td><code>summary</code></td><td>string</td><td>Why it ended this way</td></tr>
        <tr><td><code>stdout</code>, <code>stderr</code></td><td>string or null</td>
          <td>Output of the last test run</td></tr>
        <tr><td><code>run_id</code></td><td>string</td><td>Matches the server log lines</td></tr>
        <tr><td><code>steps</code></td><td>list</td>
          <td>Each step's name, status, duration and log lines</td></tr>
      </tbody>
    </table>
  </div>
</section>

<section class="view" data-view="architecture" hidden>
  <div class="view-head">
    <h1>Architecture &amp; Benchmarks</h1>
    <p>How a bug report becomes a verified failing test.</p>
  </div>
  <div class="panel">
    <h2>System Architecture &amp; Guardrails</h2>
    <ol class="flow">
      <li>Trigger (UI / Webhook)</li>
      <li>Repo Clone</li>
      <li>LangGraph Loop (Max __MAX_ATTEMPTS__)</li>
      <li>Offline E2B / Docker Sandbox</li>
      <li>2-Stage Verifier</li>
      <li>Verified Pytest</li>
    </ol>
  </div>
  <div class="cards">
    <div class="panel"><h2>1. Read-only <code>/workspace</code></h2>
      <p>With Docker the repository is mounted read-only. With E2B the test gets a throwaway
        copy. The agent's own tools can only search and read.</p></div>
    <div class="panel"><h2>2. <code>network_disabled=True</code></h2>
      <p>Tests run offline for at most 30 seconds. E2B switches internet access off once
        dependencies are installed. Installing them does use the network.</p></div>
    <div class="panel"><h2>3. Deterministic Exit-Code Gate <code>0/2/3/4/5</code></h2>
      <p>A passing test, a collection, internal or usage error, or no tests found is never a
        reproduction. Timeouts and the test's own mistakes are rejected too.</p></div>
    <div class="panel"><h2>4. LLM Traceback Verification</h2>
      <p>A model then checks that the failure is the reported problem. It can still be wrong,
        so read the test before relying on it.</p></div>
  </div>
  <div class="panel scroll">
    <h2>Benchmark &amp; Evaluation Results</h2>
    <table>
      <thead><tr><th>Check</th><th>Result</th></tr></thead>
      <tbody>
        <tr><td>Unit and integration tests</td><td>127+</td></tr>
        <tr><td>Verifier evaluation</td><td>26 / 32</td></tr>
        <tr><td><code>markupsafe 2.1.1</code> (real bug)</td>
          <td><span class="badge REPRODUCED">REPRODUCED</span> 1 attempt, ~19s</td></tr>
        <tr><td><code>markupsafe 2.0.1</code> (negative check)</td><td>74s</td></tr>
      </tbody>
    </table>
    <p class="note">Point-in-time results from our own runs. Timings vary with the model and
      sandbox, and this is not a SWE-bench score.</p>
  </div>
</section>

</main>
</div>

<div class="backdrop" id="backdrop" hidden></div>
<div class="drawer" id="drawer" role="dialog" aria-modal="true"
     aria-labelledby="drawer-title" inert>
  <div class="drawer-head">
    <h2 id="drawer-title">Run detail</h2>
    <button type="button" id="drawer-close" aria-label="Close">&times;</button>
  </div>
  <div class="pills">
    <span class="badge" id="run-status"></span>
    <span class="pill" id="run-target"></span>
  </div>
  <button type="button" class="primary" id="load-run">Load back into Playground</button>
  <div class="row"><h3>test_repro.py</h3></div>
  <pre id="run-test"></pre>
  <div class="row"><h3 id="run-trace-title">Matched traceback</h3></div>
  <pre id="run-trace"></pre>
  <div class="row"><h3>Steps</h3></div>
  <div id="run-steps" class="steps"></div>
</div>

<script>
const SAMPLES = __SAMPLES__;
const WORKFLOW = __WORKFLOW__;
const VIEWS = ["playground", "history", "api", "architecture"];
const HISTORY_KEY = "bugReproducer.history";
const HISTORY_LIMIT = 25;
const STEP_ICONS = { running: "\u25CF", success: "\u2713", warning: "!", failure: "\u2717" };
const $ = (id) => document.getElementById(id);
const all = (selector) => document.querySelectorAll(selector);
let view = "playground";
let running = false;
let authRequired = null;
let lastRun = null;    // {report, request} shown in the inspector
let openedRun = null;  // history entry shown in the drawer
let opener = null;     // element to focus when the drawer closes

// ---- navigation -------------------------------------------------------------

function route() {
  const name = location.hash.slice(1);
  view = VIEWS.includes(name) ? name : "playground";
  for (const section of all("[data-view]")) section.hidden = section.dataset.view !== view;
  for (const link of all("[data-nav]")) {
    if (link.dataset.nav === view) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  closeDrawer();
  if (view === "history") renderHistory();
  if (view === "api") renderSnippets();
  window.scrollTo(0, 0);
}

// ---- tabs -------------------------------------------------------------------

function selectTab(tab) {
  for (const other of tab.parentElement.querySelectorAll('[role="tab"]')) {
    const selected = other === tab;
    other.setAttribute("aria-selected", String(selected));
    other.tabIndex = selected ? 0 : -1;
    $(other.getAttribute("aria-controls")).hidden = !selected;
  }
}

for (const list of all('[role="tablist"]')) {
  const tabs = [...list.querySelectorAll('[role="tab"]')];
  tabs.forEach((tab, index) => {
    tab.addEventListener("click", () => selectTab(tab));
    tab.addEventListener("keydown", (event) => {
      const move = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
      if (!move) return;
      const next = tabs[(index + move + tabs.length) % tabs.length];
      selectTab(next);
      next.focus();
    });
  });
  selectTab(tabs[0]);
}

// ---- server config and token ------------------------------------------------

function showAuth() {
  const badge = $("auth-badge");
  const hasToken = Boolean($("token").value.trim());
  if (authRequired === null) {
    badge.textContent = "Auth status unknown";
    badge.className = "badge warn";
  } else if (authRequired) {
    badge.textContent = hasToken ? "Auth on · token entered" : "Auth on · token needed";
    badge.className = "badge " + (hasToken ? "good" : "warn");
  } else {
    badge.textContent = "Auth off";
    badge.className = "badge warn";
  }
}

async function loadConfig() {
  try {
    const response = await fetch("/api/config");
    if (!response.ok) throw new Error(response.status);
    const config = await response.json();
    authRequired = config.auth_required;
    $("config-mode").textContent = "MODE: " + config.mode;
    $("config-mode").hidden = false;
  } catch {
    authRequired = null;  // the badge says the status is unknown
  }
  showAuth();
}

// Session convenience: the token survives reloads in this tab only.
$("token").value = sessionStorage.getItem("accessToken") || "";
$("token").addEventListener("input", () => {
  sessionStorage.setItem("accessToken", $("token").value);
  showAuth();
});

// ---- form -------------------------------------------------------------------

function formValues() {
  return {
    repo_url: $("repo_url").value.trim(),
    commit: $("commit").value.trim() || null,
    issue: $("issue").value,
  };
}

function fillForm(values) {
  for (const field of ["repo_url", "commit", "issue"]) $(field).value = values[field] || "";
  renderSnippets();
}

for (const button of all("[data-sample]")) {
  button.addEventListener("click", () => fillForm(SAMPLES[button.dataset.sample]));
}
for (const field of ["repo_url", "commit", "issue"]) {
  $(field).addEventListener("input", renderSnippets);
}

// ---- display helpers --------------------------------------------------------

const PYTHON_TOKEN = new RegExp([
  String.raw`(#[^\n]*)`,
  String.raw`((?:\b[rbfuRBFU]{1,2})?(?:"{3}[\s\S]*?"{3}|'{3}[\s\S]*?'{3}` +
    String.raw`|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'))`,
  String.raw`(^[ \t]*@[\w.]+)`,
  String.raw`\b(def|class)([ \t]+)(\w+)`,
  String.raw`\b(False|None|True|and|as|assert|async|await|break|continue|del|elif|else|except` +
    String.raw`|finally|for|from|global|if|import|in|is|lambda|nonlocal|not|or|pass|raise|return` +
    String.raw`|try|while|with|yield)\b`,
  String.raw`\b(\d+(?:\.\d+)?)\b`,
].join("|"), "gm");

// Colours Python source using text nodes only, so the code is never parsed as HTML.
function highlight(target, code) {
  target.textContent = "";
  let end = 0;
  const add = (text, kind) => {
    if (!kind) return target.append(text);
    const span = document.createElement("span");
    span.className = "tok-" + kind;
    span.textContent = text;
    target.append(span);
  };
  for (const match of code.matchAll(PYTHON_TOKEN)) {
    const [text, comment, string, decorator, def, space, name, keyword] = match;
    add(code.slice(end, match.index));
    if (def) {
      add(def, "keyword");
      add(space);
      add(name, "name");
    } else {
      add(text, comment ? "comment" : string ? "string" : decorator ? "decorator"
        : keyword ? "keyword" : "number");
    }
    end = match.index + text.length;
  }
  add(code.slice(end));
}

function setBadge(element, status) {
  element.textContent = status;
  element.className = "badge " + status;
}

const attemptsText = (count) => count + (count === 1 ? " attempt" : " attempts");

async function copyText(text, button) {
  let copied = true;
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    // The clipboard API needs https or localhost.
    const area = document.createElement("textarea");
    area.value = text;
    button.after(area);
    area.select();
    copied = document.execCommand("copy");
    area.remove();
  }
  button.dataset.label = button.dataset.label || button.textContent;
  button.textContent = copied ? "Copied" : "Copy failed";
  setTimeout(() => { button.textContent = button.dataset.label; }, 1500);
}
for (const button of all("[data-copy]")) {
  button.addEventListener("click", () => copyText($(button.dataset.copy).textContent, button));
}

// ---- output inspector -------------------------------------------------------

function showReport(report, request) {
  lastRun = { report, request };
  setBadge($("status"), report.status);
  $("attempts").textContent = attemptsText(report.iterations_used);
  $("duration").textContent = report.total_duration_sec + "s";
  $("summary").textContent = report.summary;
  $("test-title").textContent =
    report.status === "REPRODUCED" ? "test_repro.py" : "test_repro.py (last tried)";
  highlight($("repro_test_code"), report.repro_test_code || "None");
  document.querySelector('[data-copy="repro_test_code"]').disabled = !report.repro_test_code;
  for (const field of ["matched_traceback", "stdout", "stderr"]) {
    $(field).textContent = report[field] || "None";
  }
  $("raw-json").textContent = JSON.stringify(report, null, 2);
  $("empty").hidden = true;
  $("error").hidden = true;
  $("result").hidden = false;
  selectTab($("tab-report"));
}

// Built in the browser from the report.
function reportMarkdown({ report, request }) {
  const block = (title, text, language = "") =>
    text ? `## ${title}\n\n~~~~${language}\n${text.trimEnd()}\n~~~~\n\n` : "";
  const title = report.status === "REPRODUCED" ? "Reproduction test" : "Last test tried";
  return `# Reproduction report: ${report.status}\n\n` +
    `- Repository: ${request.repo_url}\n- Commit: ${request.commit || "HEAD"}\n` +
    `- Attempts: ${report.iterations_used}\n- Duration: ${report.total_duration_sec}s\n\n` +
    `## Summary\n\n${report.summary}\n\n` +
    block(title, report.repro_test_code, "python") +
    block("Matched traceback", report.matched_traceback) +
    block("stdout", report.stdout) + block("stderr", report.stderr);
}
$("download").addEventListener("click", () => {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([reportMarkdown(lastRun)], { type: "text/markdown" }));
  link.download = "report.md";
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
});

// ---- running ----------------------------------------------------------------

// Steps work like a CI job log: click one to read it. Log text is only ever textContent.
function setStep(item, step) {
  const [icon, name, time] = item.querySelector("summary").children;
  item.className = "step " + step.status;
  icon.textContent = STEP_ICONS[step.status] || "?";
  icon.title = step.status;
  name.textContent = step.name;
  time.textContent = step.duration_sec === null ? "" : step.duration_sec.toFixed(1) + "s";
  // Running and failed steps open themselves, until the reader clicks one.
  if (!item.dataset.pinned) item.open = step.status === "running" || step.status === "failure";
}

function addStep(container, step) {
  const item = document.createElement("details");
  const head = document.createElement("summary");
  for (const className of ["step-icon", "step-name", "step-time"]) {
    const part = document.createElement("span");
    part.className = className;
    head.append(part);
  }
  head.addEventListener("click", () => { item.dataset.pinned = "true"; });
  item.append(head, document.createElement("pre"));
  item.querySelector("pre").textContent = (step.lines || []).map((line) => line + "\n").join("");
  container.append(item);
  setStep(item, step);
}

function renderSteps(container, saved) {
  container.replaceChildren();
  for (const step of saved || []) addStep(container, step);
}

function applyEvent(event) {
  const container = $("steps");
  const item = container.children[event.index];
  if (event.type === "step") {
    if (item) setStep(item, event.step);
    else addStep(container, event.step);
  } else if (event.type === "log" && item) {
    const output = item.querySelector("pre");
    output.append(event.line + "\n");
    output.scrollTop = output.scrollHeight;
  }
}

// Reads the JSON-lines reply and returns the report it ends with.
async function readRun(response) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    buffer += decoder.decode(value, { stream: !done });
    const lines = buffer.split("\n");
    buffer = lines.pop();
    for (const line of lines) {
      const event = JSON.parse(line);
      if (event.type === "result") return event.report;
      if (event.type === "error") throw new Error(event.detail);
      applyEvent(event);
    }
    if (done) throw new Error("The connection closed before the run finished.");
  }
}

function errorText(status, data) {
  const detail = data && data.detail;
  if (Array.isArray(detail)) {
    return detail.map((item) => item.loc.at(-1) + ": " + item.msg).join("; ");
  }
  return detail || "Request failed with HTTP " + status + ". Check the server log.";
}

function setRunning(value) {
  running = value;
  $("submit").disabled = value;
  $("submit").textContent = value ? "Reproducing…" : "Run Reproduction (⌘+Enter)";
  for (const button of all("[data-sample]")) button.disabled = value;
  $("load-run").disabled = value;
  $("progress").hidden = !value;
  document.querySelector('[data-nav="playground"]').classList.toggle("busy", value);
}

$("form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (running) return;
  const request = formValues();
  const started = performance.now();
  const tick = () => {
    $("timer").textContent = ((performance.now() - started) / 1000).toFixed(1) + "s";
  };
  $("empty").hidden = true;
  $("error").hidden = true;
  $("result").hidden = true;
  $("steps").replaceChildren();
  setRunning(true);
  tick();
  const timer = setInterval(tick, 100);
  try {
    const response = await fetch("/api/reproduce/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Access-Token": $("token").value.trim() },
      body: JSON.stringify(request),
    });
    if (!response.ok) {
      if (response.status === 401) $("token").focus();
      throw new Error(errorText(response.status, await response.json().catch(() => null)));
    }
    const data = await readRun(response);
    showReport(data, request);
    saveRun(request, data);
  } catch (error) {
    for (const item of $("steps").querySelectorAll(".running")) {
      item.classList.replace("running", "failure");
      item.querySelector(".step-icon").textContent = STEP_ICONS.failure;
    }
    $("error").textContent = error.message;
    $("error").hidden = false;
  } finally {
    clearInterval(timer);
    setRunning(false);
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") closeDrawer();
  if (event.key === "Enter" && (event.metaKey || event.ctrlKey) && view === "playground") {
    event.preventDefault();
    if (!running) $("form").requestSubmit();
  }
});

// ---- history ----------------------------------------------------------------

function loadHistory() {
  try {
    const entries = JSON.parse(localStorage.getItem(HISTORY_KEY));
    return Array.isArray(entries) ? entries.filter((e) => e && e.report && e.request) : [];
  } catch {
    return [];
  }
}

// Only the request body and the report are stored: never the access token.
function saveRun(request, report) {
  const entry = { time: new Date().toISOString(), request, report };
  const entries = [entry, ...loadHistory()].slice(0, HISTORY_LIMIT);
  while (entries.length) {
    try {
      localStorage.setItem(HISTORY_KEY, JSON.stringify(entries));
      break;
    } catch {
      entries.pop();  // storage is full or blocked: keep fewer
    }
  }
  if (view === "history") renderHistory();
}

function target(request) {
  const repo = request.repo_url.replace(/^https:\/\/(github\.com\/)?/, "");
  const commit = request.commit || "HEAD";
  return repo + " @ " + (/^[0-9a-f]{40}$/.test(commit) ? commit.slice(0, 12) : commit);
}

function renderHistory() {
  const entries = loadHistory();
  const reproduced = entries.filter((e) => e.report.status === "REPRODUCED").length;
  const total = entries.reduce((sum, e) => sum + e.report.total_duration_sec, 0);
  $("stat-total").textContent = entries.length;
  $("stat-reproduced").textContent = reproduced;
  $("stat-duration").textContent =
    entries.length ? (total / entries.length).toFixed(1) + "s" : "—";
  $("history-empty").hidden = entries.length > 0;
  $("history-table").hidden = entries.length === 0;
  $("clear-history").disabled = entries.length === 0;
  $("history-body").replaceChildren(...entries.map(historyRow));
}

function historyRow(entry) {
  const row = document.createElement("tr");
  const cell = (content, className = "") => {
    const td = document.createElement("td");
    td.className = className;
    td.append(content);
    row.append(td);
  };
  const open = document.createElement("button");
  open.type = "button";
  open.textContent = new Date(entry.time).toLocaleString();
  const badge = document.createElement("span");
  setBadge(badge, entry.report.status);
  cell(open);
  cell(target(entry.request), "repo");
  cell(badge);
  cell(String(entry.report.iterations_used));
  cell(entry.report.total_duration_sec + "s");
  row.addEventListener("click", () => openDrawer(entry, open));
  return row;
}

$("clear-history").addEventListener("click", () => {
  if (!confirm("Delete all saved runs from this browser?")) return;
  localStorage.removeItem(HISTORY_KEY);
  renderHistory();
});

// ---- history drawer ---------------------------------------------------------

function openDrawer(entry, from) {
  const report = entry.report;
  openedRun = entry;
  opener = from;
  setBadge($("run-status"), report.status);
  $("run-target").textContent = target(entry.request);
  highlight($("run-test"), report.repro_test_code || "None");
  $("run-trace-title").textContent =
    report.matched_traceback ? "Matched traceback" : "Last run output";
  $("run-trace").textContent = report.matched_traceback ||
    [report.stdout, report.stderr].filter(Boolean).join("\n") || "None";
  renderSteps($("run-steps"), report.steps);
  setDrawer(true);
  $("drawer-close").focus();
}

function setDrawer(open) {
  $("drawer").classList.toggle("open", open);
  $("drawer").inert = !open;
  $("backdrop").hidden = !open;
  $("shell").inert = open;
}

function closeDrawer() {
  if (!$("drawer").classList.contains("open")) return;
  setDrawer(false);
  if (opener) opener.focus();
}

$("drawer-close").addEventListener("click", closeDrawer);
$("backdrop").addEventListener("click", closeDrawer);
$("load-run").addEventListener("click", () => {
  if (running) return;
  fillForm(openedRun.request);
  showReport(openedRun.report, openedRun.request);
  renderSteps($("steps"), openedRun.report.steps);
  location.hash = "playground";
});

// ---- integration snippets ---------------------------------------------------

// The Playground's values go into code people will paste and run, so each one is quoted.
function renderSnippets() {
  const values = formValues();
  const body = {
    repo_url: values.repo_url || "https://github.com/owner/repo",
    commit: values.commit,
    issue: values.issue || "Describe the bug here",
  };
  const url = location.origin + "/api/reproduce";
  $("sync-note").textContent = values.repo_url || values.commit || values.issue
    ? "Snippets use the values currently in the Playground."
    : "Snippets show placeholders. Fill in the Playground and they update.";

  // JSON.stringify escapes newlines, so no line of the body can end the heredoc early.
  $("curl-snippet").textContent = [
    `curl -sS -X POST "${url}" \\`,
    `  -H "Content-Type: application/json" \\`,
    `  -H "X-Access-Token: $APP_ACCESS_TOKEN" \\`,
    `  --data-binary @- <<'JSON'`,
    JSON.stringify(body, null, 2),
    "JSON",
  ].join("\n");

  const literal = (value) => (value === null ? "None" : JSON.stringify(value));
  $("python-snippet").textContent = [
    "import os",
    "",
    "import requests",
    "",
    "payload = {",
    ...Object.entries(body).map(([key, value]) => `    "${key}": ${literal(value)},`),
    "}",
    "",
    "response = requests.post(",
    `    "${url}",`,
    "    json=payload,",
    '    headers={"X-Access-Token": os.environ.get("APP_ACCESS_TOKEN", "")},',
    "    timeout=900,  # the reply arrives only when the run finishes",
    ")",
    "response.raise_for_status()",
    "report = response.json()",
    'print(report["status"], report["summary"], sep="\\n")',
    'if report["status"] == "REPRODUCED":',
    '    print(report["repro_test_code"])',
  ].join("\n");

  // Characters that could start a GitHub ${{ }} expression or break the YAML are refused.
  const repo = /^https:\/\/[^\s${}"'\\]+$/.test(values.repo_url) ? values.repo_url : "";
  const commit = /^[A-Za-z0-9_][A-Za-z0-9._\/~^-]*$/.test(values.commit || "")
    ? values.commit : "";
  const pinned = repo ? [
    "          # Pinned from the Playground. Delete these to test this repository instead.",
    `          TARGET_REPO: ${JSON.stringify(repo)}`,
    `          TARGET_COMMIT: ${JSON.stringify(commit)}`,
  ].join("\n") + "\n" : "";
  $("workflow-snippet").textContent = WORKFLOW
    .replace("__ORIGIN__", () => location.origin)
    .replace("          # __TARGET__\n", () => pinned);
}

$("local-note").hidden = !["localhost", "127.0.0.1", "0.0.0.0"].includes(location.hostname);
window.addEventListener("hashchange", route);
renderSnippets();
route();
loadConfig();
</script>
</body>
</html>
"""


def _script_value(value: object) -> str:
    """JSON for the page script. "<" is escaped so no text can close the script element."""
    return json.dumps(value).replace("<", "\\u003c")


PAGE = (
    _TEMPLATE.replace("__MAX_ATTEMPTS__", str(MAX_ITERATIONS))
    .replace("__WORKFLOW__", _script_value(WORKFLOW_SNIPPET))
    .replace("__SAMPLES__", _script_value(SAMPLES))
)
