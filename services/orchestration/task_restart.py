"""Abandon a parked workflow and re-trigger Jira intake in one step."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from database.engine import create_platform_engine
from scripts.config import get_settings, to_host_url

from services.orchestration.intake_cursor import (
    IntakeCursorRelease,
    build_intake_cursor_release,
)
from services.orchestration.intake_retry import (
    IntakeRetryResult,
    IntakeRetryStore,
    PostgresIntakeRetryStore,
    WorkflowLiveness,
    WorkflowLivenessProbe,
    retry_intake,
    temporal_workflow_liveness,
)
from services.orchestration.repair_decision import (
    PostgresRepairDecisionStore,
    RepairDecisionStore,
    RepairSignaller,
    TemporalRepairSignaller,
    resume_repair,
)

Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class RestartResult:
    issue_key: str
    abandoned: tuple[str, ...]
    retry: IntakeRetryResult

    @property
    def restarted(self) -> bool:
        return self.retry.retriggered

    @property
    def message(self) -> str:
        if self.retry.blocked_by:
            running = ", ".join(self.retry.blocked_by)
            return f"{self.issue_key} still has a running workflow ({running}), not restarted"
        if self.retry.undetermined:
            unreachable = ", ".join(self.retry.undetermined)
            return (
                f"{self.issue_key} could not determine whether {unreachable} is still "
                "running, not restarted"
            )
        head = (
            f"abandoned {', '.join(self.abandoned)}"
            if self.abandoned
            else "no parked workflow to abandon"
        )
        return f"{self.issue_key} restarted, {head}. {self.retry.message}"


async def restart_task(
    issue_key: str,
    *,
    actor: str = "operator",
    repo: str | None = None,
    repair_store: RepairDecisionStore,
    repair_signaller: RepairSignaller,
    intake_store: IntakeRetryStore,
    liveness: WorkflowLivenessProbe,
    cursor: IntakeCursorRelease | None = None,
    settle_attempts: int = 40,
    settle_delay: float = 0.5,
    sleep: Sleep = asyncio.sleep,
) -> RestartResult:
    decision = await resume_repair(
        issue_key, retry=False, actor=actor, store=repair_store, signaller=repair_signaller
    )
    for workflow_id in decision.signalled:
        for _ in range(max(1, settle_attempts)):
            if await liveness(workflow_id) is WorkflowLiveness.ENDED:
                break
            await sleep(settle_delay)
    retry = await retry_intake(
        issue_key, store=intake_store, liveness=liveness, repo=repo, cursor=cursor
    )
    return RestartResult(issue_key, abandoned=decision.signalled, retry=retry)


async def run_restart_task(
    issue_key: str, *, actor: str = "operator", repo: str | None = None, settings: Any = None
) -> RestartResult:
    resolved = settings or get_settings()
    engine = create_platform_engine(to_host_url(resolved.database_url))
    try:
        return await restart_task(
            issue_key,
            actor=actor,
            repo=repo,
            repair_store=PostgresRepairDecisionStore(engine, tenant=resolved.tenant.strip()),
            repair_signaller=TemporalRepairSignaller(resolved),
            intake_store=PostgresIntakeRetryStore(engine, tenant=resolved.tenant),
            liveness=temporal_workflow_liveness(resolved),
            cursor=build_intake_cursor_release(resolved),
        )
    finally:
        await engine.dispose()


_PLAN_CHILD = "-plan-"
_CONTEXT_ACTIVITY = "gather_repo_context"


@dataclass(frozen=True)
class PlanSeed:
    """What a restart carries over from a run: its input, its approved plan, and its context."""

    params: Any = None
    plan: Any = None
    context: Any = None


async def read_plan_seed(history: Any, converter: Any) -> PlanSeed:
    """Decode a run's input, its last approved plan, and its repository context from history.

    Reading history needs no worker, so a run on a build whose workers stopped still seeds.
    """
    from services.orchestration.temporal_activities.planning import ContextResult
    from services.orchestration.temporal_workflows.draft_pull_request import (
        DraftPullRequestInput,
    )
    from services.orchestration.temporal_workflows.review import PlanReviewOutput

    params = plan = context = None
    context_scheduled: set[int] = set()
    for event in history.events:
        if event.HasField("workflow_execution_started_event_attributes"):
            payloads = event.workflow_execution_started_event_attributes.input.payloads
            params = (await converter.decode(payloads, [DraftPullRequestInput]))[0]
        elif event.HasField("activity_task_scheduled_event_attributes"):
            if event.activity_task_scheduled_event_attributes.activity_type.name == (
                _CONTEXT_ACTIVITY
            ):
                context_scheduled.add(event.event_id)
        elif event.HasField("activity_task_completed_event_attributes"):
            completed = event.activity_task_completed_event_attributes
            if completed.scheduled_event_id in context_scheduled:
                context = (await converter.decode(completed.result.payloads, [ContextResult]))[0]
        elif event.HasField("child_workflow_execution_completed_event_attributes"):
            child = event.child_workflow_execution_completed_event_attributes
            if _PLAN_CHILD in child.workflow_execution.workflow_id:
                decoded = (await converter.decode(child.result.payloads, [PlanReviewOutput]))[0]
                if decoded.approved and decoded.plan:
                    plan = decoded
    return PlanSeed(params=params, plan=plan, context=context)


def seeded_input(seed: PlanSeed, *, execution_id: str, build_id: str, replan: bool) -> Any:
    """The input of the run that replaces the seed's run, keeping its plan unless told to replan.

    The base commit stays the seed's, so the plan still describes the code it starts from.
    """
    from dataclasses import replace

    plan = None if replan else seed.plan
    kept = plan is not None
    return replace(
        seed.params,
        execution_id=execution_id,
        build_id=build_id,
        plan_approved=False,
        seed_plan=plan.plan if plan is not None else "",
        seed_plan_verdict=plan.verdict if plan is not None else "",
        seed_plan_attestation=plan.attestation_hash if plan is not None else "",
        seed_context_summary=seed.context.summary if kept and seed.context else "",
        seed_context_package=dict(seed.context.package) if kept and seed.context else {},
    )


START_ATTEMPTS = 3
START_RETRY_SECONDS = 2.0
_RESTART_MARK = "-redo"


def restarted_execution_id(execution_id: str) -> str:
    """The execution ID of the run a restart starts in place of ``execution_id``.

    Each restart of a restarted run numbers the next, so the ID stays within its column.
    """
    base, _, count = execution_id.partition(_RESTART_MARK)
    return f"{base}{_RESTART_MARK}{int(count) + 1 if count.isdigit() else 1}"


async def restart_from_plan(
    client: Any,
    settings: Any,
    *,
    execution_id: str,
    workflow_id: str,
    actor: str,
    store: IntakeRetryStore,
    seeder: Any,
    park_key: str = "",
    waiting: ParkWaits | None = None,
    start_attempts: int = START_ATTEMPTS,
    sleep: Sleep = asyncio.sleep,
) -> RestartResultSummary:
    """End a parked run and start one run in its place on this build, seeded with its plan.

    The old run is terminated rather than rejected, since its build may have no worker to run a
    reject. Its work claims and commit sequence are released before the new run starts, so it can
    claim the branch, and the intake record stays, so the next intake pass starts no third run.

    The restart is safe to repeat. The new run's IDs derive from the old execution, a start that
    finds the new run already started counts as done, and the old execution is settled
    CANCELLED only after the new run starts. A restart that fails part way therefore still finds
    the park waiting when the decision is sent again, and finishes.
    """
    from temporalio.exceptions import WorkflowAlreadyStartedError

    from services.orchestration.redo import PLAN, release_check
    from services.orchestration.task_queues import run_task_queue
    from services.orchestration.temporal_workflows.draft_pull_request import (
        DraftPullRequestWorkflow,
    )

    if park_key and not await (waiting or park_waits)(execution_id, park_key):
        return RestartResultSummary(False, _MOVED_ON)
    handle = client.get_workflow_handle(workflow_id)
    seed = await _run_seed(client, handle, execution_id)
    if seed is None:
        return RestartResultSummary(False, f"The history of {workflow_id} names no run to restart.")
    issue_key = seed.params.issue_key or seed.params.task_id
    checked = await release_check(client, settings, workflow_id, execution_id)
    replan = PLAN in checked.invalidated
    await _terminate(handle, f"redone on build {settings.agent_build_id} by {actor}")
    await store.clear_work_claims(issue_key)
    await store.clear_sequence_gate(issue_key)
    fresh = restarted_execution_id(execution_id)
    await seeder.seed(execution_id=fresh, task_id=seed.params.task_id, repo=seed.params.repo)
    new_workflow = f"draft-pr-{issue_key}-{fresh}"
    for attempt in range(1, start_attempts + 1):
        try:
            await client.start_workflow(
                DraftPullRequestWorkflow.run,
                seeded_input(
                    seed, execution_id=fresh, build_id=settings.agent_build_id, replan=replan
                ),
                id=new_workflow,
                task_queue=run_task_queue(settings),
            )
            break
        except WorkflowAlreadyStartedError:
            break
        except Exception:
            if attempt == start_attempts:
                raise
            await sleep(START_RETRY_SECONDS * attempt)
    await store.mark_execution_cancelled(execution_id)
    kept = "its plan from the start" if replan or seed.plan is None else "its approved plan"
    return RestartResultSummary(
        True,
        f"{issue_key} restarted on the current version as {new_workflow}, with {kept}. "
        f"The run {workflow_id} was ended.",
    )


@dataclass(frozen=True)
class RestartResultSummary:
    restarted: bool
    message: str


ParkWaits = Callable[[str, str], Awaitable[bool]]
_MOVED_ON = "This park was already decided, or the run has moved past it, so nothing was ended."


async def park_waits(execution_id: str, park_key: str, engine: Any = None) -> bool:
    """Whether the run still waits at ``park_key`` with no decision recorded for it.

    A decision on a park writes its decision event, so a run that was approved, rejected, or
    redone there has one, whichever build ran it.
    """
    from database.engine import shared_platform_engine
    from database.models.schema import audit_events, executions
    from sqlalchemy import select

    from services.integration.slack.tokens import DECISION_EVENT
    from services.orchestration.suspension import park_event_id

    resolved = engine or shared_platform_engine()
    async with resolved.connect() as conn:
        state = (
            await conn.execute(
                select(executions.c.state).where(executions.c.execution_id == execution_id)
            )
        ).scalar_one_or_none()
        decided = (
            await conn.execute(
                select(audit_events.c.event_id).where(
                    audit_events.c.event_id == park_event_id(park_key, DECISION_EVENT)
                )
            )
        ).first()
    return state == "AWAITING_HUMAN" and decided is None


async def _run_seed(client: Any, handle: Any, execution_id: str) -> PlanSeed | None:
    seed = await read_plan_seed(await handle.fetch_history(), client.data_converter)
    if seed.params is None or seed.params.execution_id != execution_id:
        return None
    return seed


async def _end_run(
    handle: Any, store: IntakeRetryStore, execution_id: str, issue_key: str, reason: str
) -> None:
    """Terminate the run and settle what its workflow would have settled had it ended itself."""
    await _terminate(handle, reason)
    await store.mark_execution_cancelled(execution_id)
    await store.clear_work_claims(issue_key)
    await store.clear_sequence_gate(issue_key)


async def _terminate(handle: Any, reason: str) -> None:
    from temporalio.service import RPCError, RPCStatusCode

    try:
        await handle.terminate(reason=reason)
    except RPCError as exc:
        if exc.status != RPCStatusCode.NOT_FOUND:
            raise


async def reject_unmovable(
    client: Any,
    *,
    execution_id: str,
    workflow_id: str,
    park_key: str,
    actor: str,
    store: IntakeRetryStore,
    audit: Callable[[Any], Awaitable[Any]],
    waiting: ParkWaits | None = None,
) -> RestartResultSummary:
    """Reject a gate park whose build may have no worker left to run the reject.

    The run is terminated, settled CANCELLED, and its claims released here, and the decision is
    recorded under the park's decision event, so a later click on the park reports it.
    """
    from services.integration.slack.tokens import DECISION_EVENT
    from services.orchestration.suspension import park_event_id
    from services.orchestration.temporal_activities.persistence import PARK_KEY, AuditEvent

    if not await (waiting or park_waits)(execution_id, park_key):
        return RestartResultSummary(False, _MOVED_ON)
    handle = client.get_workflow_handle(workflow_id)
    seed = await _run_seed(client, handle, execution_id)
    if seed is None:
        return RestartResultSummary(False, f"The history of {workflow_id} names no run to reject.")
    issue_key = seed.params.issue_key or seed.params.task_id
    await _end_run(handle, store, execution_id, issue_key, f"rejected by {actor}")
    await audit(
        AuditEvent(
            event_id=park_event_id(park_key, DECISION_EVENT),
            task_id=seed.params.task_id,
            execution_id=execution_id,
            event_type=DECISION_EVENT,
            stage=park_key.split(":")[1] if park_key.count(":") >= 3 else None,
            workflow_id=workflow_id,
            decision="rejected",
            reason=actor,
            actor_type="slack",
            actor_id=actor or None,
            correlation_ids={PARK_KEY: park_key},
        )
    )
    return RestartResultSummary(True, f"Rejected by {actor}, and the run {workflow_id} was ended.")
