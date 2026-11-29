"""Find and resume the runs parked because a model call found the model path unavailable.

A parked run waits on the ``resume_model_path`` update naming its park key, which
`services.orchestration.parks.resume_park` sends.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from services.operator_remedy import OPERATOR_ACTOR_TYPE
from services.orchestration.parks import ParkedRunFinder, resume_park
from services.orchestration.suspension import RESUME_MODEL_PATH_UPDATE, SuspendReason

INTAKE_ACTOR = "intake"
MODEL_PATH_PROBE_ACTOR = "model_path_probe"
_AWAITING_HUMAN = "AWAITING_HUMAN"


def parked_runs_query(tenant: str, *, issue_key: str = "", workflow_id: str = "") -> Any:
    """Select the workflow IDs of the tenant's runs parked on the model path.

    The execution row carries the tenant, so the suspension row is read through it. A run whose
    workflow ended without clearing its suspension row has left ``AWAITING_HUMAN``, so it is not
    selected.
    """
    from database.models.schema import executions, suspended_flows
    from sqlalchemy import select

    from services.orchestration.execution_tenant import tenant_executions

    stmt = (
        select(suspended_flows.c.workflow_id)
        .join(executions, executions.c.workflow_id == suspended_flows.c.workflow_id)
        .where(suspended_flows.c.reason == SuspendReason.MODEL_UNAVAILABLE.value)
        .where(executions.c.state == _AWAITING_HUMAN)
        .where(tenant_executions(tenant))
    )
    if issue_key:
        stmt = stmt.where(executions.c.task_id == issue_key)
    if workflow_id:
        stmt = stmt.where(suspended_flows.c.workflow_id == workflow_id)
    return stmt.distinct().order_by(suspended_flows.c.workflow_id)


class PostgresParkedRuns(ParkedRunFinder):
    async def find(self, tenant: str, *, issue_key: str = "", workflow_id: str = "") -> list[str]:
        return await self._workflow_ids(
            parked_runs_query(tenant, issue_key=issue_key, workflow_id=workflow_id)
        )


class TemporalParkResumer:
    def __init__(self, client: Any) -> None:
        self._client = client

    async def resume(self, workflow_id: str, *, actor: str, actor_type: str) -> bool:
        """Resume the run's model path park, returning whether this call resumed it."""
        return await resume_park(
            self._client,
            workflow_id,
            reason=SuspendReason.MODEL_UNAVAILABLE,
            update=RESUME_MODEL_PATH_UPDATE,
            actor=actor,
            actor_type=actor_type,
        )


class ModelPathParkRegistry:
    def __init__(self, client: Any, *, runs: PostgresParkedRuns | None = None) -> None:
        self._runs = runs or PostgresParkedRuns()
        self._resumer = TemporalParkResumer(client)

    async def parked(self, tenant: str) -> list[str]:
        return await self._runs.find(tenant)

    async def resume(self, workflow_id: str) -> bool:
        return await self._resumer.resume(
            workflow_id, actor=MODEL_PATH_PROBE_ACTOR, actor_type=INTAKE_ACTOR
        )


@dataclass(frozen=True)
class ParkResumeResult:
    target: str
    parked: tuple[str, ...]
    resumed: tuple[str, ...]

    @property
    def message(self) -> str:
        if not self.parked:
            return f"{self.target} has no run parked on the model path, nothing to resume"
        if not self.resumed:
            runs = ", ".join(self.parked)
            return f"{self.target} has already left the model path park on {runs}"
        return f"{self.target} resumed {', '.join(self.resumed)}"


async def resume_parked_runs(
    *,
    tenant: str,
    issue_key: str = "",
    workflow_id: str = "",
    actor: str,
    runs: Any,
    resumer: Any,
) -> ParkResumeResult:
    parked = await runs.find(tenant, issue_key=issue_key, workflow_id=workflow_id)
    resumed = [
        parked_id
        for parked_id in parked
        if await resumer.resume(parked_id, actor=actor, actor_type=OPERATOR_ACTOR_TYPE)
    ]
    return ParkResumeResult(issue_key or workflow_id, tuple(parked), tuple(resumed))


async def run_resume_parked_runs(
    *, issue_key: str = "", workflow_id: str = "", actor: str, settings: Any = None
) -> ParkResumeResult:
    from database.engine import create_platform_engine
    from scripts.config import get_settings, to_host_hostport, to_host_url

    from services import temporal_client

    resolved = settings or get_settings()
    engine = create_platform_engine(to_host_url(resolved.database_url, resolved))
    try:
        client = await temporal_client.connect(
            to_host_hostport(resolved.temporal_host, resolved), resolved
        )
        return await resume_parked_runs(
            tenant=resolved.tenant.strip(),
            issue_key=issue_key,
            workflow_id=workflow_id,
            actor=actor,
            runs=PostgresParkedRuns(engine),
            resumer=TemporalParkResumer(client),
        )
    finally:
        await engine.dispose()
