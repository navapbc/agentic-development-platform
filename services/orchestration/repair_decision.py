"""Signal a retry or abandon decision to a workflow parked at AWAITING_HUMAN."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any, Protocol

from database.engine import create_platform_engine
from database.models.schema import executions, suspended_flows
from scripts.config import Settings, get_settings, to_host_hostport, to_host_url
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncEngine

from services.orchestration.execution_tenant import tenant_executions
from services.orchestration.suspension import SuspendReason

_REPAIR_DECISION_SIGNAL = "submit_repair_decision"
_AWAITING_HUMAN = "AWAITING_HUMAN"


@dataclass(frozen=True)
class RepairDecisionResult:
    issue_key: str
    retry: bool
    signalled: tuple[str, ...]
    limit_parked: tuple[str, ...] = ()
    unconfirmed: tuple[str, ...] = ()

    @property
    def resumed(self) -> bool:
        return bool(self.signalled)

    @property
    def message(self) -> str:
        verb = "retry" if self.retry else "abandon"
        if self.signalled:
            parts = [
                f"Sent the {verb} decision for {self.issue_key} to {', '.join(self.signalled)}"
            ]
        elif self.limit_parked or self.unconfirmed:
            parts = [f"Sent no {verb} decision for {self.issue_key}"]
        else:
            return f"{self.issue_key} has no workflow parked for human repair, nothing to resume"
        if self.limit_parked:
            parts.append(
                f"skipped the runs parked at a limit ({', '.join(self.limit_parked)}), which "
                "continue through a limit grant or end with inv repair --abandon"
            )
        if self.unconfirmed:
            parts.append(
                f"skipped the runs whose park could not be read ({', '.join(self.unconfirmed)}), "
                "so run the retry again once their worker answers"
            )
        return ", and ".join(parts)


class RepairDecisionStore(Protocol):
    async def parked_workflow_ids(self, issue_key: str) -> list[str]: ...


class RepairSignaller(Protocol):
    async def signal_repair_decision(
        self, workflow_id: str, *, retry: bool, actor: str
    ) -> None: ...


async def resume_repair(
    issue_key: str,
    *,
    retry: bool,
    actor: str,
    store: RepairDecisionStore,
    signaller: RepairSignaller,
) -> RepairDecisionResult:
    parked = await store.parked_workflow_ids(issue_key)
    for workflow_id in parked:
        await signaller.signal_repair_decision(workflow_id, retry=retry, actor=actor)
    return RepairDecisionResult(issue_key, retry=retry, signalled=tuple(parked))


class PostgresRepairDecisionStore:
    """Find the parked workflows of one tenant, so a decision never reaches another tenant's run
    on the same issue in the shared Temporal namespace.

    A run parked at its limit takes the repair decision as its abandon, so a retry store excludes
    it with ``exclude_limit_parks`` and leaves it to a limit grant.
    """

    def __init__(
        self, engine: AsyncEngine, *, tenant: str, exclude_limit_parks: bool = False
    ) -> None:
        self._engine = engine
        self._tenant = tenant
        self._exclude_limit_parks = exclude_limit_parks

    async def parked_workflow_ids(self, issue_key: str) -> list[str]:
        stmt = (
            select(executions.c.workflow_id)
            .where(executions.c.task_id == issue_key)
            .where(tenant_executions(self._tenant))
            .where(executions.c.state == _AWAITING_HUMAN)
            .where(executions.c.workflow_id.is_not(None))
        )
        if self._exclude_limit_parks:
            stmt = stmt.where(
                ~exists()
                .where(suspended_flows.c.workflow_id == executions.c.workflow_id)
                .where(suspended_flows.c.reason == SuspendReason.LIMIT_REACHED.value)
            )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt.distinct())).all()
        return [row.workflow_id for row in rows]


class ParkReason(Protocol):
    async def __call__(self, workflow_id: str) -> str | None: ...


class LiveLimitParkFilter:
    """Skip a run whose live park is a limit park, which its stored suspension can trail.

    A run whose park cannot be read is skipped too, because a run on a build older than the
    limit park guard reads a retry at a limit park as its abandon.
    """

    def __init__(self, store: RepairDecisionStore, park_reason: ParkReason) -> None:
        self._store = store
        self._park_reason = park_reason
        self.unconfirmed: list[str] = []

    async def parked_workflow_ids(self, issue_key: str) -> list[str]:
        kept = []
        for workflow_id in await self._store.parked_workflow_ids(issue_key):
            reason = await self._park_reason(workflow_id)
            if reason is None:
                self.unconfirmed.append(workflow_id)
            elif reason != SuspendReason.LIMIT_REACHED.value:
                kept.append(workflow_id)
        return kept


_QUERY_TIMEOUT = timedelta(seconds=10)


class TemporalRepairSignaller:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def park_reason(self, workflow_id: str) -> str | None:
        """Return the reason the run is parked, or None when the query fails."""
        from temporalio.client import WorkflowQueryFailedError, WorkflowQueryRejectedError
        from temporalio.service import RPCError

        from services import temporal_client
        from services.orchestration.suspension import SUSPENSION_STATE_QUERY

        client = await temporal_client.connect(
            to_host_hostport(self._settings.temporal_host), self._settings
        )
        try:
            state = await client.get_workflow_handle(workflow_id).query(
                SUSPENSION_STATE_QUERY, rpc_timeout=_QUERY_TIMEOUT
            )
        except RPCError, WorkflowQueryFailedError, WorkflowQueryRejectedError:
            return None
        return str((state or {}).get("reason") or "")

    async def signal_repair_decision(self, workflow_id: str, *, retry: bool, actor: str) -> None:
        from temporalio.service import RPCError, RPCStatusCode

        from services import temporal_client

        client = await temporal_client.connect(
            to_host_hostport(self._settings.temporal_host), self._settings
        )
        handle = client.get_workflow_handle(workflow_id)
        try:
            await handle.signal(_REPAIR_DECISION_SIGNAL, args=[retry, actor])
        except RPCError as exc:
            if exc.status == RPCStatusCode.NOT_FOUND:
                return
            raise


async def run_repair_decision(
    issue_key: str, *, retry: bool, actor: str = "operator", settings: Any = None
) -> RepairDecisionResult:
    resolved = settings or get_settings()
    engine = create_platform_engine(to_host_url(resolved.database_url))
    tenant = resolved.tenant.strip()
    signaller = TemporalRepairSignaller(resolved)
    stored = PostgresRepairDecisionStore(engine, tenant=tenant, exclude_limit_parks=retry)
    live = LiveLimitParkFilter(stored, signaller.park_reason)
    try:
        result = await resume_repair(
            issue_key,
            retry=retry,
            actor=actor,
            store=live if retry else stored,
            signaller=signaller,
        )
        if not retry:
            return result
        parked = await PostgresRepairDecisionStore(engine, tenant=tenant).parked_workflow_ids(
            issue_key
        )
        skipped = tuple(
            workflow_id
            for workflow_id in parked
            if workflow_id not in result.signalled and workflow_id not in live.unconfirmed
        )
        return replace(result, limit_parked=skipped, unconfirmed=tuple(live.unconfirmed))
    finally:
        await engine.dispose()
