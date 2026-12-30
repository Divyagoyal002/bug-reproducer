"""Prompts and context budgeting.

No chat history is carried between calls: each prompt is rebuilt from the state with
hard per-section limits. MAX_PROMPT_CHARS (about 5.3k tokens at a conservative 3
characters per token) plus tool schemas and the reply stays under 8k tokens.
"""

MAX_PROMPT_CHARS = 16_000
ISSUE_CHARS = 3500
SNIPPETS_CHARS = 6000
SNIPPET_CHARS = 3500
SEARCH_CHARS = 2000
TEST_CHARS = 2500
OUTPUT_CHARS = 2000
FEEDBACK_CHARS = 600

SYSTEM = (
    "You reproduce bugs in a Python repository by writing one failing pytest test. "
    "You never fix the bug. Never guess a module path or name: inspect the repository "
    "files before importing from them. Be brief."
)
VERIFIER_SYSTEM = "You are a strict reviewer of bug reproduction tests."

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_code",
            "description": "Regex search of the repository. Returns up to 30 matching lines.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "sub_path": {"type": "string", "description": "Directory or file, default ."},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read numbered lines from a repository file (at most 150).",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                },
                "required": ["file_path"],
            },
        },
    },
]


def clip(text: str, limit: int) -> str:
    """Shorten to `limit` characters, keeping the start and the end (where traces are)."""
    if len(text) <= limit:
        return text
    marker = "\n...[cut]...\n"
    head = (limit - len(marker)) // 2
    return text[:head] + marker + text[-(limit - len(marker) - head) :]


def _messages(*sections: tuple[str, str], system: str = SYSTEM) -> list[dict]:
    body = "\n\n".join(f"## {title}\n{text}" for title, text in sections if text)
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": clip(body, MAX_PROMPT_CHARS - len(system))},
    ]


def _snippets(files_read: dict[str, str]) -> str:
    """Most recently read files first, until the budget runs out."""
    blocks: list[str] = []
    used = 0
    for path, snippet in reversed(files_read.items()):
        block = f"### {path}\n{snippet}"
        if used + len(block) > SNIPPETS_CHARS:
            block = clip(block, max(SNIPPETS_CHARS - used, 200))
        blocks.append(block)
        used += len(block)
        if used >= SNIPPETS_CHARS:
            break
    return "\n".join(blocks)


def _recent(entries: list[str], limit: int) -> str:
    return "\n".join(entries)[-limit:]


def plan(issue: str) -> list[dict]:
    return _messages(
        ("Issue", clip(issue, ISSUE_CHARS)),
        (
            "Task",
            "Call search_code up to 3 times to find the code involved. Search for function, "
            "class or error-message names from the issue.",
        ),
    )


def explore(state) -> list[dict]:
    return _messages(
        ("Issue", clip(state.issue_description, ISSUE_CHARS)),
        ("Search results", _recent(state.search_results, SEARCH_CHARS)),
        ("Already read", _snippets(state.files_read)),
        ("Searches already run (do not repeat)", "\n".join(state.search_history[-15:])),
        ("Why the last attempt failed", clip(state.feedback, FEEDBACK_CHARS)),
        (
            "Task",
            "Call read_file on the code you need to understand before writing the test, "
            "or search_code for something new. You must have read the file that defines "
            "everything the test will import. If you have, reply DONE.",
        ),
    )


def write(state) -> list[dict]:
    previous = state.current_test_code or ""
    result = state.last_execution
    output = f"{result.stdout}\n{result.stderr}".strip() if result else ""
    return _messages(
        ("Issue", clip(state.issue_description, ISSUE_CHARS)),
        ("Repository code", _snippets(state.files_read) or "(nothing read yet)"),
        ("Your previous test", clip(previous, TEST_CHARS)),
        ("Its output", clip(output, OUTPUT_CHARS) if previous else ""),
        ("Why it was rejected", clip(state.feedback, FEEDBACK_CHARS)),
        (
            "Task",
            "Write a complete test file with one test function. Do NOT wrap the buggy call in "
            "`pytest.raises(...)` or `try/except` to catch the bug. Write a test asserting the "
            "EXPECTED non-buggy behavior (e.g., `assert fn(...) == expected_value`), so `pytest` "
            "FAILS (`exit_code == 1`) while the bug exists and PASSES once fixed. Call the real "
            "repository code with valid inputs from the issue and never raise the error "
            "yourself. Import from the repository root (or src/), and only modules and names "
            "you can see in the Repository code section. Do not mock the code under "
            "test. No network access. Reply with one ```python code block only.",
        ),
    )


def verify(issue: str, test_code: str, stdout: str, stderr: str, origin: str) -> list[dict]:
    return _messages(
        ("Issue", clip(issue, ISSUE_CHARS)),
        ("test_repro.py", clip(test_code, TEST_CHARS)),
        ("pytest stdout", stdout[-3500:]),
        ("pytest stderr", stderr[-800:]),
        ("Where the exception was raised", origin),
        (
            "Task",
            "A good reproduction test calls the repository code and fails because of the "
            "reported bug. Fill in: reported_problem (what the issue says goes wrong), "
            "observed_failure (what the output shows and where), then is_valid.\n"
            "is_valid MUST be true when pytest failed on an unhandled exception or a failed "
            "assertion about the repository code's behaviour AND it is the reported problem. "
            "An exception raised in repository code by a normal call is the code's fault, not "
            "the test's.\n"
            "Otherwise is_valid is false: the failure is a different problem, or it comes from "
            "a mistake in test_repro.py (syntax or import error, wrong arguments, its own "
            "raise statement, or an expected value that contradicts the issue).",
        ),
        system=VERIFIER_SYSTEM,
    )
