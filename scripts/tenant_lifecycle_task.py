"""The tenant lifecycle operations on audit events, schedules, run signals, termination, and purge.

The management plane in services.tenant_admin runs these operations as activities of its tenant
lifecycle workflows. This command runs one of them directly, one subcommand per run, with the
management plane's settings and identity. It serves no tenant itself, and each subcommand names
the tenant it acts on. Model keys and teams are deleted through the tenant broker.

- ``audit`` writes one lifecycle audit event for a transition's start or completion.
- ``pause-schedules`` records the platform disable, which the tenant's Resume jobs button cannot
  clear, and pauses the tenant's intake and reap schedules. ``resume-schedules`` clears the
  disable and unpauses the schedules it paused.
- ``signal`` sends ``tenant_lifecycle`` to every open run of the tenant and records or clears the
  ``tenant_disabled`` park of each run it signals.
- ``list-executions`` prints the open executions on the tenant's task queues, one JSON object per
  line.
- ``terminate`` closes every open run of the tenant at its next checkpoint and settles what each
  closed run left behind, since a run closed for removal schedules no activity.
- ``purge-data`` deletes a removed tenant's operational rows, LiteLLM team, workspace, and
  repository indexes, and keeps every audit event and evidence row.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from database.engine import shared_platform_engine
from database.models.schema import (
    admin_posts,
    executions,
    limit_grants,
    model_path_health,
    orphan_artifacts,
    parked_run_caps,
    run_file_impact,
    sequence_gate,
    side_effects,
    slack_approver_groups,
    suspended_flows,
    task_snapshots,
    tenant_bundle_activations,
    tenant_disables,
    tenant_pauses,
    usage_metrics,
    work_claims,
)
from services.coordination.claims import CLAIMED, WorkClaimStore
from services.orchestration.suspension import (
    TENANT_LIFECYCLE_SIGNAL,
    ResumeOn,
    SuspendReason,
    TenantRunState,
)
from services.orchestration.suspension_store import SuspensionRecord, SuspensionStore
from services.orchestration.task_queues import TENANT_NAME, review_task_queue, tenant_task_queue
from services.orchestration.temporal_activities.persistence import AuditEvent
from sqlalchemy import Table, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from scripts.config import Settings, get_settings

LOG = "[tenant-lifecycle]"
LIFECYCLE_EVENT = "TENANT_LIFECYCLE"
TENANT_REMOVED = "TENANT_REMOVED"
RUN_WORKFLOW_TYPE = "DraftPullRequestWorkflow"
RUN_REMOVED_OUTCOME = "tenant_removed"
TRANSITIONS = (
    "create",
    "update",
    "disable",
    "enable",
    "terminate-runs",
    "remove",
    "purge",
    "break-lease",
)
PHASES = ("start", "complete")
TERMINATE_WAIT_SECONDS = 600.0
OPERATOR = "operator"
TENANTS_ROOT_ENV = "TENANT_LIFECYCLE_TENANTS_ROOT"
INDEX_ROOT_ENV = "TENANT_LIFECYCLE_INDEX_ROOT"


@dataclass(frozen=True)
class RunExecution:
    execution_id: str
    task_id: str


@dataclass(frozen=True)
class HeldClaim:
    claim_id: str
    owner_workflow_id: str


@dataclass(frozen=True)
class OpenExecution:
    workflow_id: str
    run_id: str
    workflow_type: str
    task_queue: str


class LifecycleStore(Protocol):
    async def run_execution(self, tenant: str, workflow_id: str) -> RunExecution | None: ...

    async def held_claims(self, tenant: str, execution_id: str) -> list[HeldClaim]: ...

    async def mark_removed(self, execution_id: str) -> None: ...

    async def purge(self, tenant: str) -> dict[str, int]: ...


class TenantDisableMarker(Protocol):
    async def mark_disabled(self, tenant: str, actor: str, at: datetime) -> None: ...

    async def clear_disabled(self, tenant: str) -> bool: ...


@dataclass
class LifecycleServices:
    temporal: Any
    store: LifecycleStore
    pauses: TenantDisableMarker
    claims: WorkClaimStore
    suspensions: SuspensionStore
    audit: Callable[[AuditEvent], Awaitable[Any]]
    litellm: Any


class PostgresLifecycleStore:
    def __init__(self, engine: AsyncEngine | Any = None) -> None:
        self._engine = engine

    def _get_engine(self) -> Any:
        if self._engine is None:
            self._engine = shared_platform_engine()
        return self._engine

    async def run_execution(self, tenant: str, workflow_id: str) -> RunExecution | None:
        stmt = (
            select(executions.c.execution_id, executions.c.task_id)
            .where(executions.c.tenant == tenant, executions.c.workflow_id == workflow_id)
            .order_by(executions.c.created_at.desc())
        )
        async with self._get_engine().connect() as conn:
            row = (await conn.execute(stmt)).first()
        return RunExecution(row.execution_id, row.task_id) if row else None

    async def held_claims(self, tenant: str, execution_id: str) -> list[HeldClaim]:
        stmt = select(work_claims.c.claim_id, work_claims.c.owner_workflow_id).where(
            work_claims.c.tenant == tenant,
            work_claims.c.execution_id == execution_id,
            work_claims.c.state == CLAIMED,
        )
        async with self._get_engine().connect() as conn:
            rows = (await conn.execute(stmt)).all()
        return [HeldClaim(row.claim_id, row.owner_workflow_id or "") for row in rows]

    async def mark_removed(self, execution_id: str) -> None:
        stmt = (
            update(executions)
            .where(executions.c.execution_id == execution_id)
            .values(state=TENANT_REMOVED, updated_at=func.now())
        )
        async with self._get_engine().begin() as conn:
            await conn.execute(stmt)

    async def purge(self, tenant: str) -> dict[str, int]:
        """Delete the tenant's operational rows in one transaction and return the count per table.

        ``audit_events`` and ``evidence_artifacts`` stay, because they index the audit trail and
        the Object Lock evidence a purge keeps. Executions go last, after every row that names one.
        """
        tables: list[Table] = [
            task_snapshots,
            usage_metrics,
            run_file_impact,
            suspended_flows,
            side_effects,
            work_claims,
            sequence_gate,
            orphan_artifacts,
            slack_approver_groups,
            model_path_health,
            limit_grants,
            tenant_pauses,
            tenant_disables,
            parked_run_caps,
            tenant_bundle_activations,
            admin_posts,
            executions,
        ]
        counts: dict[str, int] = {}
        async with self._get_engine().begin() as conn:
            for table in tables:
                result = await conn.execute(delete(table).where(table.c.tenant == tenant))
                counts[table.name] = result.rowcount
        return counts


def tenant_queues(settings: Settings, tenant: str) -> tuple[str, str]:
    return tenant_task_queue(settings, tenant), review_task_queue(settings, tenant)


def open_executions_query(queues: Sequence[str], workflow_type: str = "") -> str:
    on_queues = " OR ".join(f'TaskQueue = "{queue}"' for queue in queues)
    query = f'ExecutionStatus = "Running" AND ({on_queues})'
    return f'{query} AND WorkflowType = "{workflow_type}"' if workflow_type else query


async def open_executions(
    client: Any, settings: Settings, tenant: str, workflow_type: str = ""
) -> list[OpenExecution]:
    query = open_executions_query(tenant_queues(settings, tenant), workflow_type)
    return [
        OpenExecution(
            execution.id, execution.run_id or "", execution.workflow_type, execution.task_queue
        )
        async for execution in client.list_workflows(query)
    ]


def tenant_schedule_ids(settings: Settings, tenant: str) -> list[str]:
    from services.integration.tickets import TICKET_BACKENDS
    from services.orchestration.task_queues import tenant_schedule_id

    from scripts.intake import intake_schedule_id

    scoped = settings.model_copy(update={"tenant": tenant})
    return [
        *(intake_schedule_id(scoped, source) for source in TICKET_BACKENDS),
        tenant_schedule_id(settings.reap_schedule_id, scoped),
    ]


def disabled_note(tenant: str) -> str:
    from services.orchestration.tenant_jobs import tenant_disabled_reason

    return f"paused because {tenant_disabled_reason(tenant)}"


async def _schedule_state(handle: Any) -> Any | None:
    from temporalio.service import RPCError, RPCStatusCode

    try:
        return (await handle.describe()).schedule.state
    except RPCError as exc:
        if exc.status != RPCStatusCode.NOT_FOUND:
            raise
        return None


async def write_audit(
    services: LifecycleServices,
    *,
    tenant: str,
    actor: str,
    transition: str,
    phase: str,
    record_version: str,
) -> str:
    """Write the lifecycle event, keyed on the transition, phase, and record version it names."""
    return await services.audit(
        AuditEvent(
            event_id=f"tenant:{tenant}:{LIFECYCLE_EVENT}:{transition}:{phase}:{record_version}",
            tenant=tenant,
            task_id="",
            execution_id=f"tenant:{tenant}",
            event_type=LIFECYCLE_EVENT,
            stage=phase,
            decision=transition,
            actor_type=OPERATOR,
            actor_id=actor,
            correlation_ids={
                "tenant": tenant,
                "transition": transition,
                "phase": phase,
                "record_version": record_version,
            },
        )
    )


async def pause_schedules(
    services: LifecycleServices, settings: Settings, tenant: str, actor: str
) -> list[str]:
    """Record the platform disable, then pause each running schedule of the tenant.

    The disable is recorded first, so a worker that starts between the two steps installs the
    schedules paused. A schedule already paused for another reason keeps its own note.
    """
    await services.pauses.mark_disabled(tenant, actor, datetime.now(UTC))
    paused = []
    for schedule_id in tenant_schedule_ids(settings, tenant):
        handle = services.temporal.get_schedule_handle(schedule_id)
        state = await _schedule_state(handle)
        if state is None or state.paused:
            continue
        await handle.pause(note=disabled_note(tenant))
        paused.append(schedule_id)
    return paused


async def resume_schedules(
    services: LifecycleServices, settings: Settings, tenant: str, actor: str
) -> list[str]:
    """Clear the platform disable and unpause the schedules the disable paused."""
    await services.pauses.clear_disabled(tenant)
    resumed = []
    for schedule_id in tenant_schedule_ids(settings, tenant):
        handle = services.temporal.get_schedule_handle(schedule_id)
        state = await _schedule_state(handle)
        if state is None or not state.paused or state.note != disabled_note(tenant):
            continue
        await handle.unpause(note=f"resumed by {actor}")
        resumed.append(schedule_id)
    return resumed


async def _signal(handle: Any, state: TenantRunState) -> bool:
    """Signal the run, returning False when it closed before the signal reached it."""
    from temporalio.service import RPCError, RPCStatusCode

    try:
        await handle.signal(TENANT_LIFECYCLE_SIGNAL, state.value)
    except RPCError as exc:
        if exc.status != RPCStatusCode.NOT_FOUND:
            raise
        return False
    return True


def _run_handle(services: LifecycleServices, run: OpenExecution) -> Any:
    return services.temporal.get_workflow_handle(run.workflow_id, run_id=run.run_id or None)


async def signal_runs(
    services: LifecycleServices, settings: Settings, tenant: str, state: TenantRunState
) -> list[str]:
    """Signal each open run of the tenant and record or clear its ``tenant_disabled`` park.

    A run already parked for another reason keeps that park's row, because its decision buttons
    and resume path read it, and the run takes the disable at its next stage transition.
    """
    runs = await open_executions(services.temporal, settings, tenant, RUN_WORKFLOW_TYPE)
    reasons = {row.workflow_id: row.reason for row in await services.suspensions.list_open()}
    signalled = []
    for run in runs:
        if not await _signal(_run_handle(services, run), state):
            continue
        signalled.append(run.workflow_id)
        reason = reasons.get(run.workflow_id)
        if state == TenantRunState.DISABLED and reason is None:
            await services.suspensions.record(
                SuspensionRecord(
                    workflow_id=run.workflow_id,
                    reason=SuspendReason.TENANT_DISABLED.value,
                    resume_on=ResumeOn.TENANT_ENABLED.value,
                    tenant=tenant,
                )
            )
        elif state == TenantRunState.ACTIVE and reason == SuspendReason.TENANT_DISABLED.value:
            await services.suspensions.clear(run.workflow_id)
    return signalled


async def _closed_outcome(handle: Any) -> str:
    from temporalio.client import WorkflowFailureError

    try:
        result = await handle.result()
    except WorkflowFailureError as exc:
        return type(exc.cause).__name__
    return str(result.get("status", "")) if isinstance(result, dict) else ""


@dataclass(frozen=True)
class TerminateReport:
    settled: list[str]
    ended_otherwise: dict[str, str]
    still_open: list[str]


async def _settle_removed_run(
    services: LifecycleServices, settings: Settings, tenant: str, actor: str, workflow_id: str
) -> None:
    """Do what a run settles when it ends, for a run its removal closed without activities.

    Like the run's own finalization, a run model key that cannot be deleted is reported and
    left to expire at its access TTL.
    """
    run = await services.store.run_execution(tenant, workflow_id)
    await services.suspensions.clear(workflow_id)
    if run is None:
        print(f"{LOG} {workflow_id} closed with no execution record of tenant {tenant}")
        return
    released = [
        claim.claim_id
        for claim in await services.store.held_claims(tenant, run.execution_id)
        if await services.claims.release(claim.claim_id, owner_workflow_id=claim.owner_workflow_id)
    ]
    await services.store.mark_removed(run.execution_id)
    key_error = ""
    try:
        await services.litellm.delete_keys(tenant, [run.execution_id])
    except Exception as exc:  # noqa: BLE001
        key_error = str(exc)
        print(f"{LOG} the model key of {run.execution_id} expires at its TTL instead ({exc})")
    await services.audit(
        AuditEvent(
            event_id=f"{run.execution_id}:{TENANT_REMOVED}",
            task_id=run.task_id,
            execution_id=run.execution_id,
            event_type=TENANT_REMOVED,
            stage="SETTLING",
            new_state=TENANT_REMOVED,
            decision="released" if released else "no_claim_held",
            reason=f"run model key not deleted: {key_error}" if key_error else None,
            workflow_id=workflow_id,
            actor_type=OPERATOR,
            actor_id=actor,
            correlation_ids={"tenant": tenant, "claims": released},
        )
    )


async def terminate_runs(
    services: LifecycleServices,
    settings: Settings,
    tenant: str,
    actor: str,
    wait_seconds: float,
) -> TerminateReport:
    """Close every open run of the tenant at its next checkpoint and settle each one closed.

    A run on a build without the ``tenant_lifecycle`` handler ignores the signal and stays open
    past the wait, as does any run that does not reach a checkpoint within it.
    """
    runs = await open_executions(services.temporal, settings, tenant, RUN_WORKFLOW_TYPE)
    waits: dict[str, asyncio.Task[str]] = {}
    for run in runs:
        handle = _run_handle(services, run)
        if await _signal(handle, TenantRunState.REMOVING):
            waits[run.workflow_id] = asyncio.ensure_future(_closed_outcome(handle))
    if waits:
        await asyncio.wait(waits.values(), timeout=wait_seconds)
    settled, ended_otherwise, still_open = [], {}, []
    for workflow_id, wait in waits.items():
        if not wait.done():
            wait.cancel()
            still_open.append(workflow_id)
            continue
        outcome = wait.result()
        if outcome != RUN_REMOVED_OUTCOME:
            ended_otherwise[workflow_id] = outcome
            continue
        await _settle_removed_run(services, settings, tenant, actor, workflow_id)
        settled.append(workflow_id)
    return TerminateReport(settled, ended_otherwise, still_open)


def _tenant_index_dirs(index_root: Path, tenant: str) -> list[Path]:
    """The tenant's SCIP and Zoekt directories under the mounted repository index root."""
    from services.repository_intelligence.indexing.reindex import IndexRoots

    defaults = IndexRoots.default()
    base = defaults.scip.parents[1]
    mounted = IndexRoots(
        index_root / defaults.scip.relative_to(base), index_root / defaults.zoekt.relative_to(base)
    ).for_tenant(tenant)
    return [mounted.scip, mounted.zoekt]


def _remove_tree(path: Path) -> bool:
    if not path.exists():
        return False
    shutil.rmtree(path)
    return True


async def purge_data(
    services: LifecycleServices,
    tenant: str,
    tenants_root: Path | None,
    index_root: Path | None,
) -> None:
    """Delete the tenant's rows and LiteLLM team, and its workspace and index directories under
    each root the process mounts."""
    counts = await services.store.purge(tenant)
    for table, count in counts.items():
        print(f"{LOG} deleted {count} {table} row(s) of tenant {tenant}")
    if await services.litellm.delete_team(tenant):
        print(f"{LOG} deleted the LiteLLM team {tenant}")
    paths = [
        *([tenants_root / tenant] if tenants_root is not None else []),
        *(_tenant_index_dirs(index_root, tenant) if index_root is not None else []),
    ]
    for path in paths:
        if _remove_tree(path):
            print(f"{LOG} deleted {path}")


def _tenant(value: str) -> str:
    if not TENANT_NAME.match(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a tenant name")
    return value


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Audit a tenant's lifecycle and drive its schedules, runs, and data."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name: str, help_text: str, *, actor: bool = True) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--tenant", required=True, type=_tenant)
        if actor:
            sub.add_argument(
                "--actor", required=True, help="The administrator who ran the command."
            )
        return sub

    audit = command("audit", "Write one lifecycle audit event.")
    audit.add_argument("--transition", required=True, choices=TRANSITIONS)
    audit.add_argument("--phase", required=True, choices=PHASES)
    audit.add_argument("--record-version", required=True, help="Registry record version.")
    command("pause-schedules", "Record the platform disable and pause the tenant's schedules.")
    command("resume-schedules", "Clear the platform disable and unpause the tenant's schedules.")
    signal = command("signal", "Send the tenant state to every open run.", actor=False)
    signal.add_argument(
        "--state",
        required=True,
        choices=(TenantRunState.ACTIVE.value, TenantRunState.DISABLED.value),
        help="Removal goes through terminate, which settles each run it closes.",
    )
    command("list-executions", "Print the open executions on the tenant's queues.", actor=False)
    terminate = command("terminate", "Close every open run and settle each one closed.")
    terminate.add_argument("--wait-seconds", type=float, default=TERMINATE_WAIT_SECONDS)
    command("purge-data", "Delete a removed tenant's retained data, keeping its audit events.")
    return parser.parse_args(argv)


async def run(
    argv: Sequence[str] | None,
    *,
    services: LifecycleServices,
    settings: Settings,
    environ: Mapping[str, str] | None = None,
) -> int:
    args = parse_args(argv)
    tenant = args.tenant
    if args.command == "audit":
        event_id = await write_audit(
            services,
            tenant=tenant,
            actor=args.actor,
            transition=args.transition,
            phase=args.phase,
            record_version=args.record_version,
        )
        print(f"{LOG} recorded {event_id}")
    elif args.command == "pause-schedules":
        paused = await pause_schedules(services, settings, tenant, args.actor)
        print(f"{LOG} disabled tenant {tenant} and paused {', '.join(paused) or 'no schedule'}")
    elif args.command == "resume-schedules":
        resumed = await resume_schedules(services, settings, tenant, args.actor)
        print(f"{LOG} enabled tenant {tenant} and unpaused {', '.join(resumed) or 'no schedule'}")
    elif args.command == "signal":
        signalled = await signal_runs(services, settings, tenant, TenantRunState(args.state))
        print(f"{LOG} sent {args.state} to {len(signalled)} run(s): {', '.join(signalled)}")
    elif args.command == "list-executions":
        for execution in await open_executions(services.temporal, settings, tenant):
            print(json.dumps(asdict(execution), sort_keys=True))
    elif args.command == "terminate":
        report = await terminate_runs(services, settings, tenant, args.actor, args.wait_seconds)
        for workflow_id in report.settled:
            print(f"{LOG} closed {workflow_id} as tenant_removed and settled it")
        for workflow_id, outcome in report.ended_otherwise.items():
            print(f"{LOG} {workflow_id} ended on its own as {outcome or 'an unknown outcome'}")
        for workflow_id in report.still_open:
            print(f"{LOG} {workflow_id} is still open after {args.wait_seconds:g} seconds")
        return 1 if report.still_open else 0
    elif args.command == "purge-data":
        values = os.environ if environ is None else environ
        missing = [name for name in (TENANTS_ROOT_ENV, INDEX_ROOT_ENV) if not values.get(name)]
        if missing:
            print(f"{LOG} purge-data needs the mounted paths {', '.join(missing)}")
            return 1
        await purge_data(
            services, tenant, Path(values[TENANTS_ROOT_ENV]), Path(values[INDEX_ROOT_ENV])
        )
    return 0


async def _main(argv: Sequence[str] | None) -> int:
    from services import temporal_client
    from services.coordination.claims import PostgresWorkClaimStore
    from services.identity.local_issuer import ISSUER_KEY_SETTING
    from services.orchestration.suspension_store import PostgresSuspensionStore
    from services.orchestration.task_queues import tenant_namespace
    from services.orchestration.temporal_activities.persistence import record_audit_event
    from services.orchestration.tenant_jobs import PostgresTenantPauses
    from services.tenant_admin.broker import management_broker

    settings = get_settings()
    engine = shared_platform_engine()
    namespace = tenant_namespace(parse_args(argv).tenant)
    services = LifecycleServices(
        temporal=await temporal_client.connect(
            settings.temporal_host, settings, namespace=namespace
        ),
        store=PostgresLifecycleStore(engine),
        pauses=PostgresTenantPauses(engine),
        claims=PostgresWorkClaimStore(engine),
        suspensions=PostgresSuspensionStore(engine),
        audit=record_audit_event,
        litellm=management_broker(settings, os.environ.get(ISSUER_KEY_SETTING, "")),
    )
    return await run(argv, services=services, settings=settings)


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(_main(argv))


if __name__ == "__main__":
    from services.temporal_client import exit_without_finalization

    exit_without_finalization(main())
