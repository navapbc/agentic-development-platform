"""The platform operations the tenant lifecycle activities drive beyond a single resource.

The run, schedule, and data operations are those of scripts.tenant_lifecycle_task, run against
the tenant's namespace over the management plane's platform connection. Model keys and teams go
through the tenant broker, and a tenant's team limits carry the budget its active grants add. In
AWS the tenant's namespaces deploy and tear down through the eks-deployer task under its eks-deploy
Lease. In the local stack inv local-up deploys them, so a rollout or teardown only reports that.
Each completed operation is audited and its result posted to the administrator channel.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable, Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any

from scripts.config import Settings
from sqlalchemy.ext.asyncio import AsyncEngine

from services.integration.litellm_admin import TeamLimits
from services.orchestration.suspension import TenantRunState
from services.orchestration.task_queues import tenant_namespace, tenant_task_queue
from services.tenant_admin import model
from services.tenant_admin.activities import LifecycleAudit
from services.tenant_admin.broker import ManagementBroker

log = logging.getLogger(__name__)

LIFECYCLE_EVENT = "TENANT_LIFECYCLE"
TENANTS_ROOT_ENV = "TENANT_LIFECYCLE_TENANTS_ROOT"
INDEX_ROOT_ENV = "TENANT_LIFECYCLE_INDEX_ROOT"
DEPLOYER_LOG = "[tenant-admin]"
RUN_LIMITS_QUERY_TIMEOUT = timedelta(seconds=10)


class EksDeployer:
    """Run the eks-deployer task with a command and wait for it to exit."""

    def __init__(self, deployer: Mapping[str, Any], clients: Callable[[str], Any]) -> None:
        self._deployer = dict(deployer)
        self._clients = clients

    async def run(self, command: list[str]) -> None:
        from scripts.eks_deploy import run_deployer

        await asyncio.to_thread(
            run_deployer, self._clients("ecs"), self._clients("logs"), self._deployer, command
        )


class PlatformOperations:
    def __init__(
        self,
        *,
        settings: Settings,
        temporal: Any,
        engine: Callable[[], AsyncEngine],
        broker: ManagementBroker,
        limits: TeamLimits,
        deployer: EksDeployer | None,
        environ: Mapping[str, str] | None = None,
        team_limits: Callable[[str], Awaitable[None]] | None = None,
        slack: Any = None,
    ) -> None:
        from services.temporal_client import TenantClients

        self._settings = settings
        self._temporal = temporal
        self._tenants = TenantClients(temporal)
        self._engine = engine
        self._broker = broker
        self._limits = limits
        self._deployer = deployer
        self._environ = os.environ if environ is None else environ
        self._team_limits = team_limits
        self._slack = slack

    def _lifecycle(self, tenant: str) -> Any:
        from scripts.tenant_lifecycle_task import LifecycleServices, PostgresLifecycleStore

        from services.coordination.claims import PostgresWorkClaimStore
        from services.orchestration.suspension_store import PostgresSuspensionStore
        from services.orchestration.temporal_activities.persistence import record_audit_event
        from services.orchestration.tenant_jobs import PostgresTenantPauses

        engine = self._engine()
        return LifecycleServices(
            temporal=self._tenants.for_tenant(tenant),
            store=PostgresLifecycleStore(engine),
            pauses=PostgresTenantPauses(engine),
            claims=PostgresWorkClaimStore(engine),
            suspensions=PostgresSuspensionStore(engine),
            audit=record_audit_event,
            litellm=self._broker,
        )

    async def rollout(self, tenant: str) -> None:
        if self._deployer is None:
            log.info("%s inv local-up deploys tenant %s in the local stack", DEPLOYER_LOG, tenant)
            return
        await self._deployer.run(["deploy"])

    async def teardown(self, tenant: str) -> None:
        if self._deployer is None:
            log.info("%s inv local-up removes tenant %s in the local stack", DEPLOYER_LOG, tenant)
            return
        await self._deployer.run(["teardown-tenant", tenant])

    async def workflow_pollers(self, tenant: str) -> int:
        from temporalio.api.enums.v1 import TaskQueueType
        from temporalio.api.taskqueue.v1 import TaskQueue
        from temporalio.api.workflowservice.v1 import DescribeTaskQueueRequest
        from temporalio.service import RPCError, RPCStatusCode

        try:
            described = await self._temporal.workflow_service.describe_task_queue(
                DescribeTaskQueueRequest(
                    namespace=tenant_namespace(tenant),
                    task_queue=TaskQueue(name=tenant_task_queue(self._settings, tenant)),
                    task_queue_type=TaskQueueType.TASK_QUEUE_TYPE_WORKFLOW,
                )
            )
        except RPCError as exc:
            if exc.status != RPCStatusCode.NOT_FOUND:
                raise
            return 0
        return len(described.pollers)

    async def apply_team_limits(self, tenant: str) -> None:
        if self._team_limits is not None:
            await self._team_limits(tenant)
            return
        await self._broker.apply_team_limits(tenant, self._limits)

    async def pause_schedules(self, tenant: str, actor: str) -> None:
        from scripts.tenant_lifecycle_task import pause_schedules

        await pause_schedules(self._lifecycle(tenant), self._settings, tenant, actor)

    async def resume_schedules(self, tenant: str, actor: str) -> None:
        from scripts.tenant_lifecycle_task import resume_schedules

        await resume_schedules(self._lifecycle(tenant), self._settings, tenant, actor)

    async def signal_runs(self, tenant: str, state: TenantRunState) -> None:
        from scripts.tenant_lifecycle_task import signal_runs

        await signal_runs(self._lifecycle(tenant), self._settings, tenant, state)

    async def terminate_runs(self, tenant: str, actor: str) -> None:
        from scripts.tenant_lifecycle_task import TERMINATE_WAIT_SECONDS, terminate_runs

        report = await terminate_runs(
            self._lifecycle(tenant), self._settings, tenant, actor, TERMINATE_WAIT_SECONDS
        )
        if report.still_open:
            raise RuntimeError(
                f"runs of tenant {tenant} are still open: {', '.join(report.still_open)}"
            )

    async def revoke_service_key(self, tenant: str) -> None:
        await self._broker.delete_keys(tenant, [], service_key=True)

    async def purge_data(self, tenant: str) -> None:
        from scripts.tenant_lifecycle_task import purge_data

        roots = [self._environ.get(name, "") for name in (TENANTS_ROOT_ENV, INDEX_ROOT_ENV)]
        tenants_root, index_root = (Path(root) if root else None for root in roots)
        await purge_data(self._lifecycle(tenant), tenant, tenants_root, index_root)

    async def audit(self, event: LifecycleAudit) -> None:
        from services.orchestration.temporal_activities.persistence import (
            AuditEvent,
            record_audit_event,
        )

        await record_audit_event(
            AuditEvent(
                event_id=(
                    f"tenant:{event.tenant}:{LIFECYCLE_EVENT}:{event.operation}:complete:"
                    f"{event.workflow_id}:{event.record_version}"
                ),
                tenant=event.tenant,
                task_id="",
                execution_id=f"tenant:{event.tenant}",
                event_type=LIFECYCLE_EVENT,
                stage="complete",
                decision=event.operation,
                new_state=event.state,
                workflow_id=event.workflow_id,
                actor_type="slack_admin" if event.channel == model.SLACK else model.OPERATOR,
                actor_id=event.actor,
                correlation_ids={
                    "tenant": event.tenant,
                    "transition": event.operation,
                    "record_version": event.record_version,
                    "approvers": event.approvers,
                    "approval_principals": event.approval_principals,
                    "required_approvals": event.required,
                },
            )
        )
        if self._slack is not None:
            await self._slack.post_admin(text=outcome_text(event), blocks=[])


def outcome_text(event: LifecycleAudit) -> str:
    approvers = f" Approved by {', '.join(event.approvers)}." if event.approvers else ""
    return (
        f"The {event.operation} of tenant {event.tenant} finished in state {event.state}, "
        f"started by {event.actor}.{approvers}"
    )


def grant_resumption(client: Any) -> Callable[[Any], Awaitable[list[str]]]:
    """Resume the runs a grant releases, in the namespace of the grant's tenant."""
    from services.orchestration.limit_parks import (
        LimitParkResumption,
        PostgresLimitParkedRuns,
        TemporalLimitParkResumer,
    )
    from services.temporal_client import TenantClients

    tenants = TenantClients(client)

    async def resume(grant: Any) -> list[str]:
        resumer = TemporalLimitParkResumer(tenants.for_tenant(grant.tenant))
        return await LimitParkResumption(PostgresLimitParkedRuns(), resumer)(grant)

    return resume


def pinned_run_limit(client: Any) -> Callable[[Any], Awaitable[float | None]]:
    """Read the configured limit the run of a run-scoped request pinned at its start, by the
    run's run_limits query in the namespace of the request's tenant."""
    from database.engine import shared_platform_engine
    from database.models.schema import executions
    from sqlalchemy import select

    from services.orchestration.temporal_activities.limits import (
        RUN_LIMIT_FIELDS,
        RUN_LIMITS_QUERY,
        RunLimitsState,
    )
    from services.temporal_client import TenantClients

    tenants = TenantClients(client)

    async def read(grant: Any) -> float | None:
        field = RUN_LIMIT_FIELDS.get(grant.limit_name)
        if field is None:
            return None
        stmt = select(executions.c.workflow_id).where(
            executions.c.execution_id == grant.execution_id,
            executions.c.tenant == grant.tenant,
        )
        async with shared_platform_engine().connect() as conn:
            workflow_id = (await conn.execute(stmt)).scalar_one_or_none()
        if not workflow_id:
            return None
        handle = tenants.for_tenant(grant.tenant).get_workflow_handle(workflow_id)
        state = await handle.query(
            RUN_LIMITS_QUERY, result_type=RunLimitsState, rpc_timeout=RUN_LIMITS_QUERY_TIMEOUT
        )
        return None if state.configured is None else float(getattr(state.configured, field))

    return read


def admin_email(settings: Settings) -> Callable[[str, str], bool]:
    """Email the administrators' list of platform-escalation.yaml, and nothing to Slack."""
    from dataclasses import replace

    from services.orchestration.notifications import AlertMessage, deliver_admin_alert
    from services.orchestration.platform_escalation import process_admin_destination

    def send(subject: str, body: str) -> bool:
        destination = process_admin_destination()
        if destination is None or not destination.emails:
            return False
        message = AlertMessage(subject=subject, body=body, issue_key="")
        return bool(deliver_admin_alert(message, settings, replace(destination, slack_channel="")))

    return send
