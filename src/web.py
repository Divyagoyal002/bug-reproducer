"""Web UI and API over the pipeline: uvicorn src.web:app --host 127.0.0.1 --port 8000

Set APP_ACCESS_TOKEN before exposing it: without it, anyone can start a run.
"""

import hmac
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


# Report text comes from untrusted repositories, so the script only ever sets textContent.
PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bug Reproducer</title>
<style>
  :root { color-scheme: light dark; }
  body { max-width: 760px; margin: 2rem auto; padding: 0 1rem;
         font: 16px/1.5 system-ui, sans-serif; }
  label { display: block; margin-top: 1rem; font-weight: 600; }
  input, textarea { box-sizing: border-box; width: 100%; padding: .5rem; font: inherit; }
  button { margin-top: 1rem; padding: .6rem 1.2rem; font: inherit; cursor: pointer; }
  button:disabled { cursor: progress; opacity: .6; }
  pre { overflow-x: auto; padding: .75rem; border: 1px solid #8886; border-radius: 6px;
        font-size: 13px; }
  #message.error { color: #d33; }
  #result { margin-top: 1.5rem; }
  #summary { white-space: pre-wrap; }
</style>
</head>
<body>
<h1>Bug Reproducer</h1>
<p>Give a Python repository and a bug description to get a failing pytest test.</p>
<form id="form">
  <label for="repo_url">Repository URL</label>
  <input id="repo_url" type="url" required pattern="https://.+"
         placeholder="https://github.com/owner/repo">
  <label for="commit">Commit (optional)</label>
  <input id="commit" placeholder="Defaults to HEAD">
  <label for="issue">Issue description</label>
  <textarea id="issue" rows="8" required maxlength="20000"></textarea>
  <label for="token">Access Token</label>
  <input id="token" type="password" autocomplete="off" placeholder="Optional when running locally">
  <button id="submit">Reproduce Bug</button>
</form>
<p id="message" role="status"></p>
<section id="result" hidden>
  <h2>Status: <span id="status"></span></h2>
  <p id="summary"></p>
  <h3>repro_test_code</h3>
  <pre id="repro_test_code"></pre>
  <h3>matched_traceback</h3>
  <pre id="matched_traceback"></pre>
</section>
<script>
const $ = (id) => document.getElementById(id);

function errorText(status, data) {
  const detail = data && data.detail;
  if (Array.isArray(detail)) {
    return detail.map((item) => item.loc.at(-1) + ": " + item.msg).join("; ");
  }
  return detail || "Request failed with HTTP " + status + ". Check the server log.";
}

$("form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const started = Date.now();
  const message = $("message");
  const tick = () => {
    const seconds = Math.round((Date.now() - started) / 1000);
    message.textContent = "Cloning, building and testing... " + seconds + "s";
  };
  message.className = "";
  $("result").hidden = true;
  $("submit").disabled = true;
  tick();
  const timer = setInterval(tick, 1000);
  try {
    const response = await fetch("/api/reproduce", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Access-Token": $("token").value.trim() },
      body: JSON.stringify({
        repo_url: $("repo_url").value.trim(),
        commit: $("commit").value.trim() || null,
        issue: $("issue").value,
      }),
    });
    const data = await response.json().catch(() => null);
    if (!response.ok || !data) throw new Error(errorText(response.status, data));
    $("status").textContent = data.status;
    $("summary").textContent = data.summary;
    $("repro_test_code").textContent = data.repro_test_code || "None";
    $("matched_traceback").textContent = data.matched_traceback || "None";
    $("result").hidden = false;
    message.textContent = "";
  } catch (error) {
    message.className = "error";
    message.textContent = error.message;
  } finally {
    clearInterval(timer);
    $("submit").disabled = false;
  }
});
</script>
</body>
</html>
"""
