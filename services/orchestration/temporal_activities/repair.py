"""Temporal activities for the REPAIRING stage: analyse a CI failure and apply a sandbox repair."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from temporalio import activity


@dataclass
class AnalyzeCIFailureRequest:
    failure_summary: str
    repo: str = ""


@dataclass
class AnalyzeCIFailureResult:
    actionable: bool
    category: str
    instruction: str


@dataclass
class ApplyCIRepairRequest:
    task_id: str
    execution_id: str
    repo: str
    base: str
    commit: str
    instruction: str
    failure_summary: str = ""
    changed_paths: tuple[str, ...] = ()
    task: str = ""
    base_commit: str = ""


@dataclass
class ApplyCIRepairResult:
    applied: bool
    changed_files: list[str] = field(default_factory=list)
    cost: float = 0.0
    tokens: int = 0
    cache_read_tokens: int = 0
    llm_calls: int = 0
    terminal_reason: str = ""


@activity.defn
async def analyze_ci_failure(req: AnalyzeCIFailureRequest) -> AnalyzeCIFailureResult:
    import asyncio

    from scripts.config import get_settings

    from services.integration.credentials import ConfigError
    from services.orchestration.checks.config import checks_for_repo
    from services.orchestration.langgraph.ci_repair import ACTIONABLE, analyze_failure

    settings = get_settings()
    try:
        config = checks_for_repo(req.repo, settings) if req.repo else None
    except ConfigError:
        # The fix command only sharpens the repair instruction, so a malformed checks.yaml must
        # degrade the hint rather than fail an analysis that never needed the config before.
        config = None
    use_model, api_key = settings.repair_analysis_use_llm, ""
    if use_model:
        from services.integration import model_keys
        from services.tenant_broker.client import BrokerRefused

        try:
            api_key = await model_keys.service_key()
        except BrokerRefused as exc:
            # The model only sharpens the instruction, so the analysis goes on without it.
            activity.logger.warning("no model key for the repair instruction (%s)", exc)
            use_model = False
    plan = await asyncio.to_thread(
        analyze_failure,
        req.failure_summary,
        use_model=use_model,
        fix_command=config.fix_command if config else "",
        api_key=api_key,
    )
    return AnalyzeCIFailureResult(
        actionable=plan.status == ACTIONABLE,
        category=plan.category,
        instruction=plan.instruction,
    )


@activity.defn
async def apply_ci_repair(req: ApplyCIRepairRequest) -> ApplyCIRepairResult:
    from scripts.config import get_settings

    from services.orchestration.langgraph.ci_repair import instruction_for_task
    from services.orchestration.temporal_activities.implementation import (
        _admitted_runtime,
        _budget_stopped_outcome,
        _build_materializer,
        platform_steps_note,
    )

    materializer = _build_materializer()
    workspace = await materializer.materialize(
        repo=req.repo,
        task_id=req.task_id,
        execution_id=req.execution_id,
        base=req.base,
        commit_sha=req.commit,
    )
    if await _project_autofix(req, workspace.path):
        changed = await materializer.changed_paths(workspace)
        if changed and await _keeps_task_change(materializer, workspace, req.base_commit):
            return ApplyCIRepairResult(applied=True, changed_files=changed)
    note = platform_steps_note(req.repo, get_settings())
    context = "\n\n".join(part for part in (req.failure_summary, note) if part)
    runtime = await _admitted_runtime(req.repo, req.execution_id)
    outcome = await runtime.run_implementation(
        execution_id=req.execution_id,
        task=instruction_for_task(req.instruction, req.task),
        context=context,
        workspace_source=str(Path(workspace.path).resolve()),
        task_id=req.task_id,
    )
    outcome = await _budget_stopped_outcome(req.execution_id, outcome)
    changed = await materializer.changed_paths(workspace)
    applied = bool(changed) and await _keeps_task_change(materializer, workspace, req.base_commit)
    return ApplyCIRepairResult(
        applied=applied,
        changed_files=changed,
        cost=outcome.cost,
        tokens=outcome.tokens,
        cache_read_tokens=outcome.cache_read_tokens,
        llm_calls=outcome.llm_calls,
        terminal_reason=outcome.terminal_reason,
    )


async def _keeps_task_change(materializer, workspace, base_commit: str) -> bool:
    """Whether any of the task's work still survives in the workspace.

    A repair that leaves the tree identical to the commit the branch started from has satisfied
    the checks by deleting the work, which would otherwise publish a branch that is green and
    empty. That outcome is reported as an unapplied repair so the workflow escalates it rather
    than committing it.
    """
    if not base_commit:
        return True
    try:
        surviving = await materializer.diff_paths_against(workspace, base_commit)
    except Exception:  # noqa: BLE001
        activity.logger.warning("could not compare the repair against its base", exc_info=True)
        return True
    if surviving:
        return True
    activity.logger.error(
        "repair reverted the task change, leaving the branch identical to %s",
        base_commit,
        extra={"repair_outcome": "reverted-task-change", "base_commit": base_commit},
    )
    return False


def _record_fix_outcome(outcome: str, **fields: object) -> None:
    """Name which path the project fix took, so a degrade to agent repair is visible.

    The incident this path was built for was invisible precisely because a silent fallback looked
    identical to a fix that ran, so every exit from `_project_autofix` names itself here.
    """
    activity.logger.info(
        "project autofix outcome=%s", outcome, extra={"fix_outcome": outcome, **fields}
    )


async def _project_autofix(req: ApplyCIRepairRequest, workspace_path: str) -> bool:
    """Run the repo's declared fix command in its own image and keep only verified, in-scope edits.

    Returns whether the fix resolved the failure. A fixer that edits files without making the
    project's checks pass is discarded, so the LLM repair still runs. Every failure degrades to
    the agent repair rather than propagating, because this path is an optimisation and the
    activity runs with maximum_attempts=1.
    """
    import shutil
    import tempfile

    from scripts.config import get_settings

    from services.orchestration.checks.config import checks_for_repo
    from services.orchestration.checks.runner import ChecksSpec, checks_runner
    from services.orchestration.langgraph.ci_repair import failing_files
    from services.orchestration.temporal_activities.checks import _clean_checkout

    settings = get_settings()
    config = checks_for_repo(req.repo, settings)
    if config is None or not config.fix_command:
        _record_fix_outcome("no-fix-command")
        return False

    checkout = tempfile.mkdtemp(prefix="fix-")
    staging = tempfile.mkdtemp(prefix="fix-out-")
    try:
        _clean_checkout(workspace_path, checkout)
        result = await checks_runner(settings).run_fix(
            ChecksSpec(
                repo=req.repo,
                execution_id=req.execution_id,
                checkout_dir=checkout,
                command=config.command,
                fix_command=config.fix_command,
                image=config.image,
                build=config.build,
                working_dir=config.working_dir,
                changed_paths=tuple(req.changed_paths),
            ),
            staging,
        )
        if result.exit_code != 0:
            _record_fix_outcome("fix-exited-non-zero", exit_code=result.exit_code)
            return False
        if not result.changed_files:
            _record_fix_outcome("fix-changed-nothing")
            return False
        scope = failing_files(req.failure_summary)
        if not scope:
            _record_fix_outcome("empty-scope", changed=len(result.changed_files))
            return False
        applied = _apply_staged_files(staging, workspace_path, result.changed_files, scope)
        if applied == 0:
            _record_fix_outcome("nothing-applied", changed=len(result.changed_files))
            return False
        _record_fix_outcome("applied", applied=applied)
        return True
    except Exception:
        _record_fix_outcome("pod-failed")
        activity.logger.warning(
            "project autofix failed, falling back to agent repair", exc_info=True
        )
        return False
    finally:
        shutil.rmtree(checkout, ignore_errors=True)
        shutil.rmtree(staging, ignore_errors=True)


def _apply_staged_files(
    staging: str, workspace_path: str, changed: tuple[str, ...], scope: tuple[str, ...]
) -> int:
    """Copy verified fixes back, only for files the failure named and that already existed.

    An empty scope copies nothing. The per-file test in `in_repair_scope` answers whether a file
    is named by the scope, so an empty scope constrains nothing and would match every file. The
    fail-closed decision is therefore made here, before the loop, where it cannot be defeated by
    that default.

    Restricting to pre-existing files keeps dependency trees and tool caches the fix command
    created inside the pod out of the repository. Paths are resolved and confined to their roots
    because the manifest is produced inside the pod, where the project's fix command runs.
    """
    import shutil

    from services.orchestration.langgraph.ci_repair import in_repair_scope

    if not scope:
        return 0

    staging_root = Path(staging).resolve()
    workspace_root = Path(workspace_path).resolve()
    applied = 0
    for entry in changed:
        if not in_repair_scope(entry, scope):
            continue
        source = confined(staging_root, entry)
        target = confined(workspace_root, entry)
        if source is None or target is None:
            continue
        if not source.is_file() or not target.is_file():
            continue
        shutil.copyfile(source, target)
        applied += 1
    return applied


def confined(root: Path, entry: str) -> Path | None:
    """Resolve entry under a resolved root, rejecting a path that goes through .. or any symlink.

    A symlink is refused even when it points inside the root, because the agent can commit one
    that redirects a copy onto a file it may not change, such as one under .git/.
    """
    candidate = root / entry
    if candidate.resolve() != candidate or root not in candidate.parents:
        return None
    return candidate
