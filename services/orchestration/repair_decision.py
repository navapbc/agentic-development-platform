"""Signal a retry or abandon decision to a workflow parked at AWAITING_HUMAN."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from database.engine import create_platform_engine
from database.models.schema import executions
from scripts.config import Settings, get_settings, to_host_hostport, to_host_url
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from services.orchestration.execution_tenant import tenant_executions

_REPAIR_DECISION_SIGNAL = "submit_repair_decision"
_AWAITING_HUMAN = "AWAITING_HUMAN"


@dataclass(frozen=True)
class RepairDecisionResult:
    issue_key: str
    retry: bool
    signalled: tuple[str, ...]

    @property
    def resumed(self) -> bool:
        return bool(self.signalled)

    @property
    def message(self) -> str:
        verb = "retry" if self.retry else "abandon"
        if not self.signalled:
            return f"{self.issue_key} has no workflow parked for human repair, nothing to resume"
        workflows = ", ".join(self.signalled)
        return f"Sent the {verb} decision for {self.issue_key} to {workflows}"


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
    on the same issue in the shared Temporal namespace."""

    def __init__(self, engine: AsyncEngine, *, tenant: str) -> None:
        self._engine = engine
        self._tenant = tenant

    async def parked_workflow_ids(self, issue_key: str) -> list[str]:
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(executions.c.workflow_id)
                    .where(executions.c.task_id == issue_key)
                    .where(tenant_executions(self._tenant))
                    .where(executions.c.state == _AWAITING_HUMAN)
                    .where(executions.c.workflow_id.is_not(None))
                    .distinct()
                )
            ).all()
        return [row.workflow_id for row in rows]


class TemporalRepairSignaller:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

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
    try:
        return await resume_repair(
            issue_key,
            retry=retry,
            actor=actor,
            store=PostgresRepairDecisionStore(engine, tenant=resolved.tenant.strip()),
            signaller=TemporalRepairSignaller(resolved),
        )
    finally:
        await engine.dispose()
