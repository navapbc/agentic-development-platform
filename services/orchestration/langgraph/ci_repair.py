"""Bounded LangGraph stage that classifies a CI failure and plans a single repair instruction."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

ACTIONABLE = "actionable"
UNREPAIRABLE = "unrepairable"

_FAILURE_MARKERS = (
    "fail",
    "error",
    "traceback",
    "assert",
    "reformat",
    "severity",
    "ruff",
    "bandit",
    "pytest",
    "security",
    "issue",
    "shell=",
    # Prettier and eslint name the offending file on its own "[warn] <path>" line, which carries
    # no other marker and is what the repair agent needs to locate the change.
    "[warn]",
)

# eslint's stylish output names the file on a bare path line above its violations, and that line
# carries no marker of its own, so it is kept by adjacency to the violation it heads.
_FILE_HEADING = re.compile(r"^\S+\.[A-Za-z][A-Za-z0-9]{0,5}$")


# Package managers emit advisory lines that carry failure words such as "security" without
# describing the failure under repair, and they would otherwise crowd out the diagnosis. buildah
# ends every failed `buildah run` with "Error: exit status N", which only repeats the exit code,
# and when the command printed no failure word of its own it would be the whole summary.
_BUILDAH_EXIT = re.compile(r"^Error: exit status \d+$")


def _is_noise(line: str) -> bool:
    stripped = line.strip()
    return stripped.lower().startswith(("npm warn", "npm notice")) or bool(
        _BUILDAH_EXIT.match(stripped)
    )


def _is_detail(line: str) -> bool:
    """Whether the line continues the block a failure line heads, rather than starting output."""
    return bool(line.strip()) and line[:1] in (" ", "\t")


def _bridges_detail(lines: list[str], index: int) -> bool:
    """Whether a blank line sits inside a detail block rather than ending it."""
    for line in lines[index + 1 :]:
        if not line.strip():
            continue
        return _is_detail(line)
    return False


def failure_summary(log_text: str, *, max_lines: int = 120) -> str:
    """Pick the failure-relevant lines from a check log, within max_lines.

    Line-oriented tools such as ruff, prettier and eslint put the whole finding on the matched
    line. A test runner instead prints the name of the failing test on that line and the
    diagnosis, such as the assertion diff or the snapshot that no longer matches, in the indented
    block beneath it. That block is kept so the repair agent is shown what differs rather than
    only the name of the test that failed.

    Over max_lines the summary keeps the first block of adjacent picked lines, up to half of
    max_lines, then a line counting the picked lines it leaves out, and fills the rest with the
    last picked lines. A command such as ``npm ci`` names its cause at the top and follows it
    with usage text, while a test run ends with its tally.
    """
    lines = log_text.splitlines()
    keep = [False] * len(lines)
    for index, line in enumerate(lines):
        if _is_noise(line) or not any(m in line.lower() for m in _FAILURE_MARKERS):
            continue
        if index and _FILE_HEADING.match(lines[index - 1]):
            keep[index - 1] = True
        keep[index] = True
        for offset in range(index + 1, len(lines)):
            detail = _is_detail(lines[offset])
            bridge = not lines[offset].strip() and _bridges_detail(lines, offset)
            if not (detail or bridge):
                break
            keep[offset] = True
    picked = [index for index, kept in enumerate(keep) if kept]
    if len(picked) > max_lines:
        first_block = 1
        while first_block < len(picked) and picked[first_block] == picked[first_block - 1] + 1:
            first_block += 1
        head = min(first_block, max_lines // 2)
        tail = picked[len(picked) - (max_lines - head - 1) :]
        omitted = len(picked) - head - len(tail)
        return "\n".join(
            [
                *(lines[index] for index in picked[:head]),
                f"[{omitted} more matching lines omitted]",
                *(lines[index] for index in tail),
            ]
        )
    return "\n".join(lines[index] for index in picked)


TEST_FAILURE = "test_failure"
LINT = "lint"
SECURITY = "security"
BUILD = "build"
UNKNOWN = "unknown"

_TEST_MARKERS = ("AssertionError", "FAILED", "assert ", "pytest", "test failed")
_LINT_MARKERS = (
    "ruff",
    "flake8",
    "lint",
    "E501",
    "would reformat",
    "format",
    "prettier",
    "code style",
    "eslint",
    "✖",
)
_SECURITY_MARKERS = (
    ">> issue:",
    "security issue",
    "shell=true",
    "severity: high",
    "severity: medium",
)
_BUILD_MARKERS = (
    "SyntaxError",
    "ImportError",
    "ModuleNotFoundError",
    "NameError",
    "BUILD FAILURE",
    "compilation",
    # tsc reports type errors as "file.ts(1,2): error TS2322: ...".
    "error TS",
)

_INSTRUCTIONS = {
    TEST_FAILURE: (
        "The CI build failed on a test. Read the failing test output below, make the smallest "
        "change that makes the test pass without weakening the assertion, and do not edit the "
        "test to hide the failure. A recorded snapshot is generated output rather than an "
        "assertion, so when the change under repair deliberately alters what the code renders, "
        "update the stored snapshot instead of reverting the change.\n\n{summary}"
    ),
    LINT: (
        "The CI build failed on a lint or format check. Fix the violations reported below "
        "without changing behaviour, using the project's own tooling rather than a formatter "
        "from another language's ecosystem. Change only the files named in the report."
        "{fix_hint}\n\n{summary}"
    ),
    SECURITY: (
        "The CI build failed a security scan. Fix the security finding reported below by "
        "removing the unsafe code, not by suppressing it, and do not add nosec, noqa, or ignore "
        "comments.\n\n{summary}"
    ),
    BUILD: (
        "The CI build failed to build or import. Fix the syntax, import, or name error reported "
        "below.\n\n{summary}"
    ),
}


@dataclass(frozen=True)
class RepairPlan:
    status: str
    category: str
    instruction: str


def instruction_for_task(instruction: str, task: str) -> str:
    """Name the change under repair, so the repair cannot satisfy a check by undoing it.

    The repair agent reads the failure and nothing else, so an expectation that the change
    deliberately invalidated reads to it as a defect in the change rather than in the
    expectation. Reverting then looks like the smallest fix, and it leaves a branch that passes
    every check while delivering none of the work.
    """
    if not instruction.strip() or not task.strip():
        return instruction
    return (
        f"{instruction}\n\n"
        f"Task under repair: {task.strip()}\n"
        "That change is the purpose of this branch. Keep it. Undoing it, narrowing it, or "
        "restoring the behaviour it replaced is not a repair, even when doing so makes the "
        "check pass."
    )


def classify_failure(failure_summary: str) -> str:
    text = failure_summary.lower()
    if any(marker.lower() in text for marker in _BUILD_MARKERS):
        return BUILD
    if any(marker.lower() in text for marker in _SECURITY_MARKERS):
        return SECURITY
    if any(marker.lower() in text for marker in _TEST_MARKERS):
        return TEST_FAILURE
    if any(marker.lower() in text for marker in _LINT_MARKERS):
        return LINT
    return UNKNOWN


class _RepairState(TypedDict):
    summary: str
    category: str
    status: str
    instruction: str
    fix_command: str


def _classify(state: _RepairState) -> _RepairState:
    if not state["summary"].strip():
        return {**state, "category": UNKNOWN}
    return {**state, "category": classify_failure(state["summary"])}


def _route(state: _RepairState) -> str:
    if not state["summary"].strip() or state["category"] == UNKNOWN:
        return "abort"
    return "plan"


def _plan(state: _RepairState) -> _RepairState:
    template = _INSTRUCTIONS[state["category"]]
    fix_command = state.get("fix_command") or ""
    fix_hint = (
        f" The project declares its own fix command, so run `{fix_command}` before editing by hand."
        if fix_command
        else ""
    )
    return {
        **state,
        "status": ACTIONABLE,
        "instruction": template.format(summary=state["summary"].strip(), fix_hint=fix_hint),
    }


_PATH_PATTERN = re.compile(r"[\w./\\@-]+\.[A-Za-z][A-Za-z0-9]{0,5}")
_PATH_NOISE = ("node_modules/", ".git/", "//")
_PROSE_NOISE = ("e.g", "i.e", "etc")


def failing_files(summary: str) -> tuple[str, ...]:
    """Extract the source paths a check named, used to bound what a repair may touch."""
    found: list[str] = []
    for raw in _PATH_PATTERN.findall(summary or ""):
        candidate = raw.strip().strip("'\"`,;:()[]").removeprefix("./")
        if "/" not in candidate and "." not in candidate:
            continue
        if not candidate or any(noise in candidate for noise in _PATH_NOISE):
            continue
        if candidate.startswith("-") or candidate.endswith("."):
            continue
        if candidate.lower() in _PROSE_NOISE:
            continue
        if candidate not in found:
            found.append(candidate)
    return tuple(found)


def in_repair_scope(changed_path: str, scope: tuple[str, ...]) -> bool:
    """A changed file is in scope when it matches a path the failure named.

    An empty scope names no file, so it constrains nothing and every path matches. Callers decide
    what an unconstrained scope means. `_apply_staged_files` treats it as fail-closed and copies
    nothing, because applying every file a project fix command touched is the whole-tree rewrite
    this scoping exists to prevent.

    A scope entry may be the shorter path, because a check reports files relative to its own
    working directory while the workspace sees them relative to the repository root. The reverse
    never holds, so a changed path that merely ends with a scope entry's parent is not a match.
    """
    if not scope:
        return True
    normalised = changed_path.removeprefix("./")
    return any(normalised == entry or normalised.endswith("/" + entry) for entry in scope)


def _abort(state: _RepairState) -> _RepairState:
    return {**state, "status": UNREPAIRABLE, "instruction": ""}


def build_repair_graph():
    graph = StateGraph(_RepairState)
    graph.add_node("classify", _classify)
    graph.add_node("plan", _plan)
    graph.add_node("abort", _abort)
    graph.add_edge(START, "classify")
    graph.add_conditional_edges("classify", _route, {"plan": "plan", "abort": "abort"})
    graph.add_edge("plan", END)
    graph.add_edge("abort", END)
    return graph.compile()


_GRAPH = build_repair_graph()


def plan_repair(failure_summary: str, *, fix_command: str = "") -> RepairPlan:
    final = _GRAPH.invoke(
        {
            "summary": failure_summary,
            "category": "",
            "status": "",
            "instruction": "",
            "fix_command": fix_command,
        }
    )
    return RepairPlan(
        status=final["status"],
        category=final["category"],
        instruction=final["instruction"],
    )


_MAX_SUMMARY_CHARS = 8000


def _repair_llm_config(settings=None, *, api_key: str = ""):
    from services.model_gateway.llm_config import llm_config_for

    return llm_config_for("repair-model", settings, api_key=api_key)


def _model_instruction(
    failure_summary: str, category: str, *, runner=None, settings=None, api_key: str = ""
) -> str:
    from observability import bind_execution
    from rebar.llm.runner import RunRequest, get_runner

    from services.prompts import load_prompt

    cfg = _repair_llm_config(settings, api_key=api_key)
    run = runner or get_runner(cfg)
    loaded = load_prompt("ci-repair")
    with bind_execution(stage="repair", prompt_version=loaded.version):
        result = run.run(
            RunRequest(
                system_prompt=loaded.text,
                instructions=(
                    f"Failure category: {category}.\n"
                    f"Failing job log:\n{failure_summary[:_MAX_SUMMARY_CHARS]}"
                ),
                config=cfg,
                reviewers=[],
            )
        )
    return str(result.get("summary") or "").strip()


def analyze_failure(
    failure_summary: str,
    *,
    use_model: bool,
    runner=None,
    settings=None,
    fix_command: str = "",
    api_key: str = "",
) -> RepairPlan:
    """Plan the repair, with the model's instruction when ``use_model``. The model call presents
    ``api_key``, the tenant's service key."""
    base = plan_repair(failure_summary, fix_command=fix_command)
    if base.status != ACTIONABLE or not use_model:
        return base
    try:
        instruction = _model_instruction(
            failure_summary, base.category, runner=runner, settings=settings, api_key=api_key
        )
    except Exception:  # noqa: BLE001
        return base
    return RepairPlan(
        status=ACTIONABLE,
        category=base.category,
        instruction=instruction or base.instruction,
    )
