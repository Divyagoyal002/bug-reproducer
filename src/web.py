"""Web UI and API over the pipeline: uvicorn src.web:app --host 127.0.0.1 --port 8000

Set APP_ACCESS_TOKEN before exposing it: without it, anyone can start a run.
"""

import hmac
import html
import json
import os

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse

from src.schemas import ReproReport
from src.service import Busy, ReproduceRequest, run_request

app = FastAPI(title="Bug Reproducer")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


def require_token(x_access_token: str = Header(default="")) -> None:
    """No-op unless APP_ACCESS_TOKEN is set. A dependency, so it runs before body validation."""
    expected = os.environ.get("APP_ACCESS_TOKEN", "").strip()
    # Compare bytes: compare_digest rejects non-ASCII strings. Headers arrive latin-1 decoded.
    if expected and not hmac.compare_digest(x_access_token.encode("latin-1"), expected.encode()):
        raise HTTPException(status_code=401, detail="Invalid or missing access token")


# A plain `def`, so FastAPI runs it in a thread and /health stays responsive.
@app.post("/api/reproduce", dependencies=[Depends(require_token)])
def reproduce(request: ReproduceRequest) -> ReproReport:
    try:
        return run_request(request)
    except Busy as exc:
        raise HTTPException(429, str(exc)) from exc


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

# __ORIGIN__ is replaced in the browser with the address the page was loaded from.
CURL_SNIPPET = """\
curl -sS -X POST "__ORIGIN__/api/reproduce" \\
  -H "Content-Type: application/json" \\
  -H "X-Access-Token: $APP_ACCESS_TOKEN" \\
  --data-binary @- <<'JSON'
{
  "repo_url": "https://github.com/pallets/markupsafe",
  "commit": "2.1.1",
  "issue": "Markup.striptags() breaks when a quoted attribute value contains '>'."
}
JSON
"""

# Issue text is written by strangers. It reaches the script only through environment
# variables: a ${{ ... }} expression inside `run` would be executed as shell code.
WORKFLOW_SNIPPET = r"""# .github/workflows/repro.yml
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
        run: |
          jq -n --arg repo "$GITHUB_SERVER_URL/$GITHUB_REPOSITORY" \
            --arg commit "$GITHUB_SHA" --arg title "$ISSUE_TITLE" --arg body "$ISSUE_BODY" \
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
<title>Autonomous Bug Reproducer</title>
<style>
  :root {
    color-scheme: light dark;
    --bg: #f5f6f8; --panel: #fff; --text: #1a1d23; --muted: #646b78; --line: #dde0e6;
    --code: #f0f2f5; --accent: #4f46e5; --green: #15803d; --amber: #b45309; --red: #c02626;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #0f1115; --panel: #171a21; --text: #e6e8ec; --muted: #9aa1ae; --line: #2a2f3a;
      --code: #0d0f13; --accent: #818cf8; --green: #4ade80; --amber: #fbbf24; --red: #f87171;
    }
  }
  * { box-sizing: border-box; }
  [hidden] { display: none !important; }
  body { margin: 0; background: var(--bg); color: var(--text);
         font: 15px/1.5 system-ui, -apple-system, sans-serif; }
  header { display: flex; flex-wrap: wrap; gap: .75rem; align-items: center;
           padding: .8rem 1.25rem; background: var(--panel);
           border-bottom: 1px solid var(--line); }
  h1 { margin: 0; font-size: 1.1rem; }
  h2 { margin: 0 0 .5rem; font-size: 1rem; }
  h3 { margin: 0; font-size: .85rem; }
  .badge { padding: .1rem .6rem; border: 1px solid var(--accent); border-radius: 99px;
           color: var(--accent); font-size: .75rem; font-weight: 600; }
  header button { margin-left: auto; }
  button { padding: .45rem .85rem; border: 1px solid var(--line); border-radius: 8px;
           background: var(--panel); color: var(--text); font: inherit; cursor: pointer; }
  button:hover:not(:disabled) { border-color: var(--accent); }
  button:disabled { cursor: not-allowed; opacity: .55; }
  button.primary { width: 100%; margin-top: 1rem; border-color: #4f46e5; background: #4f46e5;
                   color: #fff; font-weight: 600; }
  button.small { padding: .15rem .6rem; font-size: .8rem; }
  :focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  main { display: grid; gap: 1rem; max-width: 1200px; margin: 0 auto; padding: 1rem;
         align-items: start; }
  @media (min-width: 860px) { main { grid-template-columns: 5fr 7fr; } }
  .card { min-width: 0; padding: 1.1rem; background: var(--panel); border: 1px solid var(--line);
          border-radius: 12px; }
  .presets { display: flex; flex-wrap: wrap; gap: .5rem; }
  .presets button { font-size: .82rem; }
  label { display: block; margin: .9rem 0 .25rem; font-weight: 600; font-size: .85rem; }
  input, textarea { width: 100%; padding: .5rem .65rem; border: 1px solid var(--line);
                    border-radius: 8px; background: var(--bg); color: var(--text); font: inherit; }
  textarea { resize: vertical; font: 13px/1.5 ui-monospace, Menlo, monospace; }
  pre { margin: .35rem 0 0; padding: .75rem; overflow: auto; max-height: 26rem;
        background: var(--code); border: 1px solid var(--line); border-radius: 8px;
        font: 12.5px/1.5 ui-monospace, Menlo, monospace; }
  .muted { color: var(--muted); }
  .note { margin: .5rem 0 0; color: var(--muted); font-size: .8rem; }
  .row { display: flex; flex-wrap: wrap; gap: .5rem; align-items: center;
         justify-content: space-between; margin-top: 1rem; }
  .timer { font: 600 2rem/1.2 ui-monospace, Menlo, monospace; }
  ol.steps { margin: .75rem 0 0; padding: 0; list-style: none; }
  ol.steps li { padding: .3rem 0; color: var(--muted); }
  ol.steps li::before { content: "\25CB"; display: inline-block; width: 1.5rem; }
  ol.steps li.active { color: var(--text); font-weight: 600; }
  ol.steps li.active::before { content: "\25CF"; color: var(--accent);
                               animation: pulse 1s infinite alternate; }
  ol.steps li.done::before { content: "\2713"; color: var(--green); }
  @keyframes pulse { to { opacity: .25; } }
  .status { padding: .25rem .75rem; border: 1px solid currentColor; border-radius: 99px;
            font-weight: 700; font-size: .85rem; }
  .REPRODUCED { color: var(--green); }
  .NOT_REPRODUCED { color: var(--amber); }
  .ERROR { color: var(--red); }
  .pill { padding: .2rem .65rem; border: 1px solid var(--line); border-radius: 99px;
          color: var(--muted); font-size: .8rem; }
  .pills { display: flex; flex-wrap: wrap; gap: .4rem; align-items: center; }
  #summary { white-space: pre-wrap; overflow-wrap: anywhere; }
  #error { color: var(--red); overflow-wrap: anywhere; }
  .backdrop { position: fixed; inset: 0; background: #0007; z-index: 1; }
  aside { position: fixed; z-index: 2; top: 0; right: 0; bottom: 0; width: min(600px, 100%);
          overflow-y: auto; padding: 0 1.25rem 2rem; background: var(--panel);
          border-left: 1px solid var(--line); transform: translateX(100%); visibility: hidden;
          transition: transform .2s ease, visibility .2s; }
  aside.open { transform: none; visibility: visible; }
  @media (prefers-reduced-motion: reduce) { aside, li { transition: none; animation: none; } }
  .drawer-head { position: sticky; top: 0; display: flex; justify-content: space-between;
                 align-items: center; padding: .8rem 0; background: var(--panel); }
  aside section { padding: 1rem 0; border-top: 1px solid var(--line); }
  aside ul { margin: .5rem 0; padding-left: 1.2rem; }
  .flow { display: flex; flex-direction: column; align-items: stretch; gap: .1rem;
          margin: 0; padding: 0; list-style: none; text-align: center; }
  .flow li { padding: .4rem; border: 1px solid var(--line); border-radius: 8px;
             background: var(--code); font-size: .85rem; }
  .flow li + li { margin-top: 1.1rem; position: relative; }
  .flow li + li::before { content: "\2193"; position: absolute; top: -1.35rem; left: 50%;
                          color: var(--muted); }
  code { font-family: ui-monospace, Menlo, monospace; font-size: .9em; }
</style>
</head>
<body>
<header>
  <h1>Autonomous Bug Reproducer</h1>
  <span class="badge">Playground + Webhook API</span>
  <button type="button" id="about-open" aria-controls="drawer" aria-expanded="false">
    About &amp; Integration
  </button>
</header>

<main id="playground">
  <div class="card">
    <h2>Bug report</h2>
    <div class="presets">
      <button type="button" data-sample="real">Sample: Real Bug (markupsafe 2.1.1)</button>
      <button type="button" data-sample="negative">
        Sample: Negative Check (markupsafe 2.0.1)
      </button>
    </div>
    <form id="form">
      <label for="repo_url">Repository URL</label>
      <input id="repo_url" type="url" required pattern="https://.+" maxlength="500"
             placeholder="https://github.com/owner/repo">
      <label for="commit">Commit, tag or branch (optional)</label>
      <input id="commit" maxlength="100" placeholder="Defaults to HEAD">
      <label for="issue">Issue description</label>
      <textarea id="issue" rows="11" required maxlength="20000"
                placeholder="What happens, what you expected, and any traceback"></textarea>
      <label for="token">Access Token</label>
      <input id="token" type="password" autocomplete="off"
             placeholder="Optional when running locally">
      <p class="note">Kept in this tab only (sessionStorage).</p>
      <button id="submit" class="primary">Reproduce Bug</button>
    </form>
  </div>

  <div class="card" aria-live="polite">
    <h2>Verification report</h2>
    <p id="empty" class="muted">Pick a sample or describe a bug, then select Reproduce Bug.</p>

    <div id="progress" hidden>
      <div class="timer" id="timer" aria-live="off">0.0s</div>
      <ol class="steps">
        <li>1. Cloning repo &amp; building sandbox</li>
        <li>2. Exploring code &amp; drafting pytest</li>
        <li>3. Verifying traceback</li>
      </ol>
      <p class="note">
        Steps are estimated from elapsed time. The API replies only when the run is finished.
      </p>
    </div>

    <p id="error" role="alert" hidden></p>

    <section id="result" hidden>
      <div class="row">
        <div class="pills">
          <span id="status" class="status"></span>
          <span class="pill" id="attempts"></span>
          <span class="pill" id="duration"></span>
        </div>
        <button type="button" id="download">Download report.md</button>
      </div>
      <p id="summary"></p>
      <div class="row">
        <h3 id="test-title">Reproduction test (repro_test_code)</h3>
        <button type="button" class="small" data-copy="repro_test_code">Copy Test</button>
      </div>
      <pre id="repro_test_code"></pre>
      <div class="row"><h3>Matched traceback (matched_traceback)</h3></div>
      <pre id="matched_traceback"></pre>
    </section>
  </div>
</main>

<div class="backdrop" id="backdrop" hidden></div>
<aside id="drawer" role="dialog" aria-modal="true" aria-labelledby="about-title" inert>
  <div class="drawer-head">
    <h2 id="about-title">About &amp; Integration</h2>
    <button type="button" id="about-close" aria-label="Close">&times;</button>
  </div>

  <section>
    <h2>Why This Exists (Zero-Touch Triage)</h2>
    <p>This page is an interactive playground. In production, nobody needs to type a bug
      description: a machine calls <code>POST /api/reproduce</code> when something breaks.</p>
    <ul>
      <li><b>GitHub issues:</b> a workflow runs when an issue is labeled <code>bug</code>
        (snippet below).</li>
      <li><b>Sentry / Datadog alerts:</b> send the stack trace as <code>issue</code> and the
        release's commit as <code>commit</code>.</li>
      <li><b>Pre-fix guardrail:</b> an AI coding agent gets a failing test first, and only
        then attempts a patch.</li>
    </ul>
    <p class="note">Don't point a raw webhook at this API. It expects its own JSON and token
      header, and a run can take minutes, so put a CI job or a small relay in between.</p>
  </section>

  <section>
    <h2>System Architecture &amp; Guardrails</h2>
    <ol class="flow">
      <li>Event Trigger</li>
      <li>Repo Clone</li>
      <li>LangGraph Loop (max 6 attempts)</li>
      <li>Offline E2B / Docker Sandbox</li>
      <li>2-Stage Traceback Verifier</li>
      <li>Failing pytest</li>
    </ol>
    <ul>
      <li>The test runs with networking off, for at most 30 seconds. Dependency installation
        does use the network.</li>
      <li>Verification is an exit-code gate, then a model check that the traceback matches the
        report. It can still be wrong, so read the test.</li>
      <li>One run at a time (others get HTTP 429), <code>https://</code> repositories only,
        and an access token when the server sets one.</li>
    </ul>
  </section>

  <section>
    <h2>Copy-Paste Integration Snippets</h2>
    <p class="note" id="local-note" hidden>This page is on a local address, which GitHub's
      runners cannot reach. Deploy first, or replace the URL.</p>
    <div class="row">
      <h3>cURL (POST /api/reproduce)</h3>
      <button type="button" class="small" data-copy="curl-snippet">Copy</button>
    </div>
    <pre id="curl-snippet" class="snippet">__CURL__</pre>
    <div class="row">
      <h3>GitHub Actions (.github/workflows/repro.yml)</h3>
      <button type="button" class="small" data-copy="workflow-snippet">Copy</button>
    </div>
    <pre id="workflow-snippet" class="snippet">__WORKFLOW__</pre>
    <p class="note">Add the token as the repository secret <code>REPRO_ACCESS_TOKEN</code>.
      The service can only clone public repositories. Each run spends LLM and sandbox
      credits, so check who can apply the label, including through issue templates.</p>
  </section>
</aside>

<script>
const SAMPLES = __SAMPLES__;
const $ = (id) => document.getElementById(id);
const steps = document.querySelectorAll("ol.steps li");
// Seconds after which steps 2 and 3 are shown as active. An estimate, not server state.
const STEP_STARTS = [0, 6, 20];
let lastRun = null;

// Session convenience: the token survives reloads in this tab only.
$("token").value = sessionStorage.getItem("accessToken") || "";
$("token").addEventListener("input", () => {
  sessionStorage.setItem("accessToken", $("token").value);
});

for (const pre of document.querySelectorAll("pre.snippet")) {
  pre.textContent = pre.textContent.replaceAll("__ORIGIN__", window.location.origin);
}
$("local-note").hidden = !["localhost", "127.0.0.1", "0.0.0.0"].includes(location.hostname);

for (const button of document.querySelectorAll("[data-sample]")) {
  button.addEventListener("click", () => {
    const sample = SAMPLES[button.dataset.sample];
    for (const field of ["repo_url", "commit", "issue"]) $(field).value = sample[field];
  });
}

function setDrawer(open) {
  $("drawer").classList.toggle("open", open);
  $("drawer").inert = !open;
  $("backdrop").hidden = !open;
  $("playground").inert = open;
  document.querySelector("header").inert = open;
  $("about-open").setAttribute("aria-expanded", String(open));
  if (open) $("about-close").focus();
  else $("about-open").focus();
}
$("about-open").addEventListener("click", () => setDrawer(true));
$("about-close").addEventListener("click", () => setDrawer(false));
$("backdrop").addEventListener("click", () => setDrawer(false));
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && $("drawer").classList.contains("open")) setDrawer(false);
});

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
for (const button of document.querySelectorAll("[data-copy]")) {
  button.addEventListener("click", () => copyText($(button.dataset.copy).textContent, button));
}

// Built in the browser, so /api/reproduce stays unchanged.
function reportMarkdown({ report, request }) {
  const block = (title, text, language = "") =>
    text ? `## ${title}\n\n~~~~${language}\n${text.trimEnd()}\n~~~~\n\n` : "";
  const title = report.status === "REPRODUCED" ? "Reproduction test" : "Last test tried";
  return `# Reproduction report: ${report.status}\n\n` +
    `- Repository: ${request.repo_url}\n- Commit: ${request.commit || "HEAD"}\n` +
    `- Attempts: ${report.iterations_used}\n- Duration: ${report.total_duration_sec}s\n\n` +
    `## Summary\n\n${report.summary}\n\n` +
    block(title, report.repro_test_code, "python") +
    block("Matched traceback", report.matched_traceback);
}
$("download").addEventListener("click", () => {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([reportMarkdown(lastRun)], { type: "text/markdown" }));
  link.download = "report.md";
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
});

function showStep(active) {
  steps.forEach((step, index) => {
    step.classList.toggle("done", index < active);
    step.classList.toggle("active", index === active);
  });
}

function showReport(report) {
  $("status").textContent = report.status;
  $("status").className = "status " + report.status;
  const count = report.iterations_used;
  $("attempts").textContent = count + (count === 1 ? " attempt" : " attempts");
  $("duration").textContent = report.total_duration_sec + "s";
  $("summary").textContent = report.summary;
  $("test-title").textContent =
    (report.status === "REPRODUCED" ? "Reproduction test" : "Last test tried") +
    " (repro_test_code)";
  $("repro_test_code").textContent = report.repro_test_code || "None";
  document.querySelector('[data-copy="repro_test_code"]').disabled = !report.repro_test_code;
  $("matched_traceback").textContent = report.matched_traceback || "None";
  $("result").hidden = false;
}

function errorText(status, data) {
  const detail = data && data.detail;
  if (Array.isArray(detail)) {
    return detail.map((item) => item.loc.at(-1) + ": " + item.msg).join("; ");
  }
  return detail || "Request failed with HTTP " + status + ". Check the server log.";
}

function setRunning(running) {
  $("submit").disabled = running;
  $("submit").textContent = running ? "Reproducing..." : "Reproduce Bug";
  for (const button of document.querySelectorAll("[data-sample]")) button.disabled = running;
  $("progress").hidden = !running;
}

$("form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const request = {
    repo_url: $("repo_url").value.trim(),
    commit: $("commit").value.trim() || null,
    issue: $("issue").value,
  };
  const started = performance.now();
  const tick = () => {
    const seconds = (performance.now() - started) / 1000;
    $("timer").textContent = seconds.toFixed(1) + "s";
    showStep(STEP_STARTS.filter((start) => seconds >= start).length - 1);
  };
  $("empty").hidden = true;
  $("error").hidden = true;
  $("result").hidden = true;
  setRunning(true);
  tick();
  const timer = setInterval(tick, 100);
  try {
    const response = await fetch("/api/reproduce", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Access-Token": $("token").value.trim() },
      body: JSON.stringify(request),
    });
    const data = await response.json().catch(() => null);
    if (!response.ok || !data) {
      if (response.status === 401) $("token").focus();
      throw new Error(errorText(response.status, data));
    }
    lastRun = { report: data, request };
    showReport(data);
  } catch (error) {
    $("error").textContent = error.message;
    $("error").hidden = false;
  } finally {
    clearInterval(timer);
    setRunning(false);
  }
});
</script>
</body>
</html>
"""

PAGE = (
    _TEMPLATE.replace("__CURL__", html.escape(CURL_SNIPPET))
    .replace("__WORKFLOW__", html.escape(WORKFLOW_SNIPPET))
    # "<" is escaped so that no sample text can close the script element.
    .replace("__SAMPLES__", json.dumps(SAMPLES).replace("<", "\\u003c"))
)
