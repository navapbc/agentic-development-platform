"""Reset a failed ticket's intake state so the next poll relaunches it.

Before it removes anything, the retry records an audit event that lists every intake record,
work claim, and stale execution it is about to clear, so the state a failed run left behind
stays inspectable after the retrigger.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from database.engine import create_platform_engine
from database.models.schema import executions, sequence_gate, side_effects, work_claims
from scripts.config import Settings, get_settings, to_host_hostport, to_host_url
from sqlalchemy import ColumnElement, delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from services.coordination.idempotency import intake_start_target_repo, intake_start_target_tenant
from services.orchestration.intake_cursor import (
    CursorRelease,
    IntakeCursorRelease,
    build_intake_cursor_release,
)

_INTAKE_START = "intake_start"
TERMINAL_STATES = ("COMPLETED", "FAILED", "CANCELLED", "TENANT_REMOVED")


class WorkflowLiveness(StrEnum):
    """Result of a liveness probe, which can also fail to reach Temporal at all.

    UNKNOWN keeps a probe failure distinguishable from a confirmed running workflow so
    callers refuse the retry without reporting the workflow as live.
    """

    RUNNING = "running"
    ENDED = "ended"
    UNKNOWN = "unknown"


WorkflowLivenessProbe = Callable[[str], Awaitable[WorkflowLiveness]]


@dataclass(frozen=True)
class IntakeRetryResult:
    issue_key: str
    intake_cleared: int
    superseded: int
    blocked_by: tuple[str, ...]
    claims_cleared: int = 0
    undetermined: tuple[str, ...] = ()
    cursor_released: int = 0
    cursor_warning: str = ""

    @property
    def retriggered(self) -> bool:
        if self.blocked_by or self.undetermined:
            return False
        return self.intake_cleared > 0 or self.cursor_released > 0

    @property
    def message(self) -> str:
        if self.blocked_by:
            running = ", ".join(self.blocked_by)
            return f"{self.issue_key} still has a running workflow ({running}), not retriggered"
        if self.undetermined:
            unreachable = ", ".join(self.undetermined)
            return (
                f"{self.issue_key} could not determine whether {unreachable} is still "
                "running, not retriggered"
            )
        if not self.intake_cleared and not self.cursor_released:
            parts = [f"{self.issue_key} had no intake record to clear, nothing to retrigger"]
            if self.claims_cleared:
                parts.append(f"dropped {self.claims_cleared} stranded work claim(s)")
            head = ", ".join(parts)
            return f"{head}. {self.cursor_warning}" if self.cursor_warning else head
        cleared = []
        if self.intake_cleared:
            cleared.append(f"dropped {self.intake_cleared} intake dedup record(s)")
        if self.cursor_released:
            cleared.append("released the poll cursor so the next pass offers the ticket again")
        cleared.append(f"dropped {self.claims_cleared} work claim(s)")
        cleared.append(f"marked {self.superseded} stale execution(s) failed")
        listed = f"{', '.join(cleared[:-1])}, and {cleared[-1]}"
        head = f"{self.issue_key} cleared for retrigger, {listed}"
        return f"{head}. {self.cursor_warning}" if self.cursor_warning else head


RetryAudit = Callable[[str, dict[str, list[str]]], Awaitable[None]]


class IntakeRetryStore(Protocol):
    async def workflow_ids(self, issue_key: str) -> list[str]: ...

    async def describe(self, issue_key: str, repo: str | None) -> dict[str, list[str]]: ...

    async def clear_intake_dedup(self, issue_key: str, repo: str | None) -> int: ...

    async def mark_non_terminal_failed(self, issue_key: str) -> int: ...

    async def clear_sequence_gate(self, issue_key: str) -> int: ...

    async def clear_work_claims(self, issue_key: str) -> int: ...

    async def mark_execution_cancelled(self, execution_id: str) -> int: ...


async def retry_intake(
    issue_key: str,
    *,
    store: IntakeRetryStore,
    liveness: WorkflowLivenessProbe,
    repo: str | None = None,
    cursor: IntakeCursorRelease | None = None,
    audit: RetryAudit | None = None,
) -> IntakeRetryResult:
    running: list[str] = []
    undetermined: list[str] = []
    for workflow_id in await store.workflow_ids(issue_key):
        state = await liveness(workflow_id)
        if state is WorkflowLiveness.RUNNING:
            running.append(workflow_id)
        elif state is WorkflowLiveness.UNKNOWN:
            undetermined.append(workflow_id)
    if running or undetermined:
        return IntakeRetryResult(
            issue_key,
            intake_cleared=0,
            superseded=0,
            blocked_by=tuple(running),
            undetermined=tuple(undetermined),
        )
    if audit is not None:
        await audit(issue_key, await store.describe(issue_key, repo))
    intake_cleared = await store.clear_intake_dedup(issue_key, repo)
    cursor_release = await cursor.release(issue_key) if cursor is not None else CursorRelease()
    claims_cleared = await store.clear_work_claims(issue_key)
    reopened = intake_cleared or cursor_release.released
    # A stale non-terminal execution makes the next pass record the ticket as a duplicate and
    # consume the cursor release, so the rows have to be failed whichever cursor was cleared.
    superseded = await store.mark_non_terminal_failed(issue_key) if reopened else 0
    if reopened:
        await store.clear_sequence_gate(issue_key)
    return IntakeRetryResult(
        issue_key,
        intake_cleared=intake_cleared,
        superseded=superseded,
        blocked_by=(),
        claims_cleared=claims_cleared,
        cursor_released=cursor_release.released,
        cursor_warning=cursor_release.warning,
    )


class PostgresIntakeRetryStore:
    """Read and clear the intake state one tenant recorded for an issue."""

    def __init__(self, engine: AsyncEngine, *, tenant: str) -> None:
        self._engine = engine
        self._tenant = tenant

    def _tenant_executions(self) -> ColumnElement[bool]:
        return executions.c.tenant == self._tenant

    def _in_scope(self, target: str, repo: str | None) -> bool:
        if intake_start_target_tenant(target) != self._tenant:
            return False
        return repo is None or intake_start_target_repo(_INTAKE_START, target) == repo

    async def workflow_ids(self, issue_key: str) -> list[str]:
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(executions.c.workflow_id)
                    .where(executions.c.task_id == issue_key)
                    .where(self._tenant_executions())
                    .where(executions.c.workflow_id.is_not(None))
                    .distinct()
                )
            ).all()
        return [row.workflow_id for row in rows]

    async def describe(self, issue_key: str, repo: str | None) -> dict[str, list[str]]:
        """List the rows a retry of issue_key would clear or fail."""
        async with self._engine.connect() as conn:
            intake = (
                await conn.execute(
                    select(
                        side_effects.c.side_effect_key,
                        side_effects.c.target,
                        side_effects.c.status,
                        side_effects.c.result,
                    )
                    .where(side_effects.c.tenant == self._tenant)
                    .where(side_effects.c.task_id == issue_key)
                    .where(side_effects.c.operation == _INTAKE_START)
                )
            ).all()
            claims = (
                await conn.execute(
                    select(work_claims.c.claim_id, work_claims.c.execution_id, work_claims.c.state)
                    .where(work_claims.c.tenant == self._tenant)
                    .where(work_claims.c.task_id == issue_key)
                )
            ).all()
            stale = (
                await conn.execute(
                    select(executions.c.execution_id, executions.c.state, executions.c.workflow_id)
                    .where(executions.c.task_id == issue_key)
                    .where(self._tenant_executions())
                    .where(executions.c.state.not_in(TERMINAL_STATES))
                )
            ).all()
        return {
            "intake_records": [
                f"{row.side_effect_key} {row.target} {row.status} {row.result}"
                for row in intake
                if self._in_scope(str(row.target), repo)
            ],
            "work_claims": [f"{row.claim_id} {row.execution_id} {row.state}" for row in claims],
            "stale_executions": [
                f"{row.execution_id} {row.state} {row.workflow_id or ''}".strip() for row in stale
            ],
        }

    async def clear_intake_dedup(self, issue_key: str, repo: str | None) -> int:
        clause = (
            (side_effects.c.tenant == self._tenant)
            & (side_effects.c.task_id == issue_key)
            & (side_effects.c.operation == _INTAKE_START)
        )
        async with self._engine.begin() as conn:
            candidates = (
                await conn.execute(
                    select(side_effects.c.side_effect_key, side_effects.c.target).where(clause)
                )
            ).all()
            keys = [
                row.side_effect_key for row in candidates if self._in_scope(str(row.target), repo)
            ]
            if not keys:
                return 0
            return (
                await conn.execute(
                    delete(side_effects)
                    .where(side_effects.c.tenant == self._tenant)
                    .where(side_effects.c.side_effect_key.in_(keys))
                )
            ).rowcount or 0

    async def mark_non_terminal_failed(self, issue_key: str) -> int:
        async with self._engine.begin() as conn:
            return (
                await conn.execute(
                    update(executions)
                    .where(executions.c.task_id == issue_key)
                    .where(self._tenant_executions())
                    .where(executions.c.state.not_in(TERMINAL_STATES))
                    .values(state="FAILED")
                )
            ).rowcount or 0

    async def mark_execution_cancelled(self, execution_id: str) -> int:
        async with self._engine.begin() as conn:
            return (
                await conn.execute(
                    update(executions)
                    .where(executions.c.execution_id == execution_id)
                    .where(self._tenant_executions())
                    .values(state="CANCELLED")
                )
            ).rowcount or 0

    async def clear_sequence_gate(self, issue_key: str) -> int:
        async with self._engine.begin() as conn:
            return (
                await conn.execute(
                    delete(sequence_gate)
                    .where(sequence_gate.c.tenant == self._tenant)
                    .where(sequence_gate.c.task_id == issue_key)
                )
            ).rowcount or 0

    async def clear_work_claims(self, issue_key: str) -> int:
        async with self._engine.begin() as conn:
            return (
                await conn.execute(
                    delete(work_claims)
                    .where(work_claims.c.tenant == self._tenant)
                    .where(work_claims.c.task_id == issue_key)
                )
            ).rowcount or 0


def temporal_workflow_liveness(settings: Settings) -> WorkflowLivenessProbe:
    async def _probe(workflow_id: str) -> WorkflowLiveness:
        from temporalio.client import WorkflowExecutionStatus
        from temporalio.service import RPCError, RPCStatusCode

        from services import temporal_client

        try:
            client = await temporal_client.connect(
                to_host_hostport(settings.temporal_host), settings
            )
            description = await client.get_workflow_handle(workflow_id).describe()
        except RPCError as exc:
            if exc.status == RPCStatusCode.NOT_FOUND:
                return WorkflowLiveness.ENDED
            return WorkflowLiveness.UNKNOWN
        except Exception:  # noqa: BLE001
            return WorkflowLiveness.UNKNOWN
        if description.status == WorkflowExecutionStatus.RUNNING:
            return WorkflowLiveness.RUNNING
        return WorkflowLiveness.ENDED

    return _probe


def audit_retry(engine: AsyncEngine, settings: Settings) -> RetryAudit:
    """Record the rows a retry clears in the audit table and the audit object store."""

    async def _record(issue_key: str, removed: dict[str, list[str]]) -> None:
        import uuid

        import structlog
        from database.models.schema import audit_events

        from services.review.evidence import persist_audit_object

        event = {
            "event_id": uuid.uuid4().hex,
            "tenant": settings.tenant,
            "task_id": issue_key,
            "execution_id": "",
            "event_type": "intake_retry",
            "actor_type": "operator",
            "actor_id": "inv intake --retry",
            "reason": "operator retriggered intake",
            "correlation_ids": removed,
        }
        location = await persist_audit_object(event, settings)
        async with engine.begin() as conn:
            await conn.execute(audit_events.insert().values(**event, location=location))
        structlog.get_logger("intake").info("intake_retry_audited", **event)

    return _record


async def run_intake_retry(
    issue_key: str, *, repo: str | None = None, settings: Any = None
) -> IntakeRetryResult:
    resolved = settings or get_settings()
    engine = create_platform_engine(to_host_url(resolved.database_url))
    try:
        return await retry_intake(
            issue_key,
            store=PostgresIntakeRetryStore(engine, tenant=resolved.tenant),
            liveness=temporal_workflow_liveness(resolved),
            repo=repo,
            cursor=build_intake_cursor_release(resolved),
            audit=audit_retry(engine, resolved),
        )
    finally:
        await engine.dispose()
