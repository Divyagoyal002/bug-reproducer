"""LangGraph loop: plan_and_search -> explore_code -> write_repro -> run_sandbox -> verify_repro."""

import ast
import logging
import re
import time
from pathlib import Path

from langgraph.graph import END, START, StateGraph
from pydantic import Field

from src.agent import prompts
from src.agent.llm import LLM, LLMError, ToolCall
from src.evaluator.verifier import verify
from src.runlog import mark, step
from src.sandbox.runner import DockerSandbox
from src.schemas import MAX_ITERATIONS, AgentState, AgentStatus
from src.tools.repo_tools import SecurityError, read_file, search_code

log = logging.getLogger(__name__)

# Headroom for a 7B model on an 8 GB machine to write and verify a test.
MAX_RUN_SECONDS = 300
EXPLORE_ROUNDS = 2
CALLS_PER_REPLY = 3
MATCHES_SHOWN = 12
DEFAULT_READ_LINES = 80
STEP_NAMES = {
    "plan_and_search": "Plan and search",
    "explore_code": "Explore code",
    "write_repro": "Write test",
    "run_sandbox": "Run test",
    "verify_repro": "Verify result",
}


class GraphState(AgentState):
    """AgentState (docs/schema.md) plus the loop's own working memory."""

    search_results: list[str] = Field(default_factory=list)
    reads_done: list[str] = Field(default_factory=list)
    tried_tests: list[str] = Field(default_factory=list)
    feedback: str = ""
    matched_traceback: str | None = None


def extract_code(text: str) -> str:
    """The first fenced code block, or the whole reply if it has no fence."""
    block = re.search(r"```(?:python|py)?[ \t]*\n(.*?)(?:```|\Z)", text, re.DOTALL)
    return (block[1] if block else text).strip() + "\n"


def _fingerprint(code: str) -> str:
    """Ignore comments and layout when deciding whether a test was already tried."""
    try:
        return ast.dump(ast.parse(code))
    except (SyntaxError, ValueError):
        return code.strip()


def _issue_identifiers(issue: str) -> list[str]:
    """Search terms for when the model asks for none: traceback frames, then code names."""
    found = re.findall(r'File "[^"]+", line \d+, in (\w+)', issue)[::-1]
    found += re.findall(r"`([A-Za-z_][\w.]*)(?:\(\))?`", issue)
    found += re.findall(r"\b([A-Za-z_]\w*)\(", issue)
    found += re.findall(r"\b([a-z]+_\w+|[A-Z][a-z]+[A-Z]\w*)\b", issue)
    names = [name.split(".")[-1] for name in found if name != "<module>"]
    return list(dict.fromkeys(n for n in names if len(n) > 2 and not n.endswith("Error")))[:3]


class ReproAgent:
    def __init__(
        self,
        llm: LLM,
        sandbox: DockerSandbox,
        repo_path: str | Path,
        max_seconds: float = MAX_RUN_SECONDS,
    ) -> None:
        self.llm = llm
        self.sandbox = sandbox
        self.repo_path = str(repo_path)
        self.max_seconds = max_seconds
        self._deadline = 0.0
        self.graph = self._build()

    # ---- graph wiring -----------------------------------------------------------

    def _build(self):
        graph = StateGraph(GraphState)
        nodes = {
            "plan_and_search": self.plan_and_search,
            "explore_code": self.explore_code,
            "write_repro": self.write_repro,
            "run_sandbox": self.run_sandbox,
            "verify_repro": self.verify_repro,
        }
        for name, node in nodes.items():
            graph.add_node(name, self._guarded(name, node))
        graph.add_edge(START, "plan_and_search")
        order = list(nodes)
        for current, following in zip(order, order[1:], strict=False):
            graph.add_conditional_edges(
                current,
                lambda state, following=following: (
                    following if state.status == AgentStatus.RUNNING else END
                ),
                [following, END],
            )
        graph.add_conditional_edges(
            "verify_repro", self._after_verify, ["explore_code", "write_repro", END]
        )
        return graph.compile()

    @staticmethod
    def _after_verify(state: GraphState) -> str:
        if state.status != AgentStatus.RUNNING:
            return END
        result = state.last_execution
        # A syntax error needs a rewrite, not more reading.
        if result and result.exit_code == 2 and "SyntaxError" in result.stdout:
            return "write_repro"
        return "explore_code"

    def _remaining(self) -> float:
        return self._deadline - time.monotonic()

    def _out_of_time(self, state: GraphState) -> dict:
        reason = (
            f"Time budget of {self.max_seconds:.0f}s used up after {state.iteration} attempt(s)."
        )
        if state.feedback:
            reason += f" Last rejection: {state.feedback}"
        # With no test run there is no evidence either way about the bug.
        status = AgentStatus.NOT_REPRODUCED if state.tried_tests else AgentStatus.ERROR
        with step("Stop: out of time"):
            mark("warning")
            log.warning(reason)
        return {"status": status, "verification_reason": reason}

    def _guarded(self, name, node):
        """Apply the wall-clock limit and turn endpoint failures into a final status."""

        def run(state: GraphState) -> dict:
            if self._remaining() <= 0:
                return self._out_of_time(state)
            title = STEP_NAMES[name]
            # Exploring and writing belong to the attempt that is about to be made.
            attempt = state.iteration + (name in ("explore_code", "write_repro"))
            if name != "plan_and_search":
                title += f" (attempt {attempt}/{MAX_ITERATIONS})"
            failure = None
            with step(title):
                try:
                    update = node(state)
                    if update.get("status") == AgentStatus.ERROR:
                        mark("failure")
                        log.error(update["verification_reason"])
                    return update
                except LLMError as exc:
                    mark("failure")
                    log.error("LLM error: %s", exc)
                    failure = exc
            if self._remaining() <= 1:
                return self._out_of_time(state)
            return {"status": AgentStatus.ERROR, "verification_reason": f"LLM error: {failure}"}

        return run

    # ---- tools ------------------------------------------------------------------

    def _run_tools(self, state: GraphState, calls: list[ToolCall]) -> bool:
        """Execute tool calls, updating `state` in place. True if anything new was learned."""
        learned = False
        for call in calls[:CALLS_PER_REPLY]:
            args = call.arguments
            try:
                if call.name == "search_code":
                    learned |= self._search(
                        state, str(args["pattern"]), str(args.get("sub_path") or ".")
                    )
                elif call.name == "read_file":
                    start = int(args.get("start_line") or 1)
                    end = int(args.get("end_line") or start + DEFAULT_READ_LINES - 1)
                    learned |= self._read(state, str(args["file_path"]), start, end)
            except (SecurityError, ValueError, OSError, KeyError, TypeError) as exc:
                log.warning("%s failed: %s", call.name, exc)
                state.search_results.append(f"{call.name} failed: {exc}"[:300])
        return learned

    def _search(self, state: GraphState, pattern: str, sub_path: str) -> bool:
        sub_path = sub_path.removeprefix("/workspace").strip("/") or "."
        query = f"{pattern} in {sub_path}"
        if query in state.search_history:
            return False
        state.search_history.append(query)
        matches = search_code(self.repo_path, pattern, sub_path)
        lines = [
            f"{m['file']}:{m['line']}: {m['content'].strip()[:120]}"
            for m in matches[:MATCHES_SHOWN]
        ]
        log.info("search %r: %d match(es)", query, len(matches))
        log.debug("\n".join(lines))
        state.search_results.append(f"search {query!r}:\n" + ("\n".join(lines) or "no matches"))
        return True

    def _read(self, state: GraphState, file_path: str, start: int, end: int) -> bool:
        file_path = file_path.removeprefix("/workspace/")
        key = f"{file_path}:{start}-{end}"
        if key in state.reads_done:
            return False
        state.reads_done.append(key)
        text = read_file(self.repo_path, file_path, start, end)
        log.info("read %s, lines %d-%d", file_path, start, end)
        if len(text) > prompts.SNIPPET_CHARS:
            text = text[: prompts.SNIPPET_CHARS].rsplit("\n", 1)[0] + "\n[cut: read fewer lines]"
        earlier = state.files_read.pop(file_path, "")  # re-insert as most recent
        state.files_read[file_path] = f"{earlier}\n{text}".strip()[-prompts.SNIPPET_CHARS :]
        return True

    def _read_first_hit(self, state: GraphState) -> None:
        """If the model read nothing, show it the code around the best search hit."""
        hits = re.findall(r"^([^\s:]+\.py):(\d+):", "\n".join(state.search_results), re.MULTILINE)
        hits.sort(key=lambda hit: "test" in hit[0])  # prefer source over tests
        if hits:
            file, line = hits[0]
            start = max(int(line) - 10, 1)
            self._run_tools(
                state,
                [
                    ToolCall(
                        "read_file",
                        {"file_path": file, "start_line": start, "end_line": start + 59},
                    )
                ],
            )

    @staticmethod
    def _memory(state: GraphState) -> dict:
        return {
            "search_history": state.search_history,
            "search_results": state.search_results[-6:],
            "files_read": state.files_read,
            "reads_done": state.reads_done,
        }

    # ---- nodes ------------------------------------------------------------------

    def plan_and_search(self, state: GraphState) -> dict:
        reply = self.llm.chat(
            prompts.plan(state.issue_description), tools=prompts.TOOLS, timeout=self._remaining()
        )
        self._run_tools(state, reply.tool_calls)
        if not state.search_history:
            terms = _issue_identifiers(state.issue_description)
            self._run_tools(
                state, [ToolCall("search_code", {"pattern": re.escape(t)}) for t in terms]
            )
        return self._memory(state)

    def explore_code(self, state: GraphState) -> dict:
        for _ in range(EXPLORE_ROUNDS):
            if self._remaining() <= 0:
                break
            reply = self.llm.chat(
                prompts.explore(state), tools=prompts.TOOLS, timeout=self._remaining()
            )
            if not self._run_tools(state, reply.tool_calls):
                log.info("nothing new to read, moving on")
                break  # no tool call, or only repeats
        if not state.files_read:
            self._read_first_hit(state)
        return self._memory(state)

    def write_repro(self, state: GraphState) -> dict:
        reply = self.llm.chat(prompts.write(state), timeout=self._remaining())
        code = extract_code(reply.content)
        log.info("wrote a %d-line test", len(code.splitlines()))
        log.debug(code)
        return {"current_test_code": code, "iteration": state.iteration + 1}

    def run_sandbox(self, state: GraphState) -> dict:
        code = state.current_test_code or ""
        fingerprint = _fingerprint(code)
        if fingerprint in state.tried_tests:
            mark("warning")
            log.warning("skipped: this test was already run")
            return {"last_execution": None}
        original = self.sandbox.timeout_sec
        self.sandbox.timeout_sec = max(min(original, self._remaining()), 1)
        try:
            result = self.sandbox.run_test(self.repo_path, code)
        finally:
            self.sandbox.timeout_sec = original
        log.info("exit code %d after %.1fs", result.exit_code, result.duration_sec)
        for name, output in (("stdout", result.stdout), ("stderr", result.stderr)):
            if output:
                log.debug("--- %s ---\n%s", name, output)
        if result.timed_out:
            mark("warning")
            log.warning("the test timed out")
        update = {"last_execution": result, "tried_tests": [*state.tried_tests, fingerprint]}
        if result.exit_code == -1 and not result.timed_out:
            # Docker itself failed: retrying with a new test cannot help.
            update["status"] = AgentStatus.ERROR
            update["verification_reason"] = result.stderr[-1000:]
        return update

    def verify_repro(self, state: GraphState) -> dict:
        if state.last_execution is None:
            reason = "That test is identical to an earlier one. Write a different test."
        else:
            outcome = verify(
                self.llm,
                state.issue_description,
                state.current_test_code or "",
                state.last_execution,
                timeout=self._remaining(),
            )
            if outcome.reproduced:
                log.info("reproduced: %s", outcome.reason)
                return {
                    "status": AgentStatus.REPRODUCED,
                    "verification_reason": outcome.reason,
                    "matched_traceback": outcome.matched_traceback,
                }
            reason = outcome.reason
        mark("warning")
        log.info("rejected: %s", reason)
        if state.iteration >= MAX_ITERATIONS:
            return {
                "status": AgentStatus.NOT_REPRODUCED,
                "feedback": reason,
                "verification_reason": f"Gave up after {MAX_ITERATIONS} attempts. Last: {reason}",
            }
        return {"feedback": reason}

    # ---- entry point ------------------------------------------------------------

    def run(self, repo_url: str, base_commit: str, issue_description: str) -> GraphState:
        self._deadline = time.monotonic() + self.max_seconds
        initial = GraphState(
            repo_url=repo_url, base_commit=base_commit, issue_description=issue_description
        )
        final = self.graph.invoke(initial, {"recursion_limit": 8 + 5 * MAX_ITERATIONS})
        return GraphState.model_validate(final)
