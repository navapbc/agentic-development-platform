"""The activities of the tenant lifecycle workflows.

Each resource activity reads the tenant's registry record first and acts only on what the record
does not yet name, so a workflow run again after a failure creates nothing it already created.
What a backend creates is recorded in the record's resources under the operation's lease before
the next step starts. A refusal no retry can change, such as a tombstoned name, another
operation's lease, or a purge before the removal completes, fails the workflow at once.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any, Protocol, cast

from scripts.tenant_registry import (
    Platform,
    RegistryError,
    RegistryStore,
    StaleRecordError,
    State,
    StoredRecord,
    TenantRecord,
    require_removed,
)
from temporalio import activity
from temporalio.exceptions import ApplicationError

from services.orchestration.suspension import TenantRunState
from services.orchestration.task_queues import tenant_namespace
from services.tenant_admin import model
from services.tenant_admin.upload_identity import (
    UPLOAD_IDENTITY,
    UploadIdentityError,
    upload_identity_record,
    upload_trust_policy,
)


class Backend(Protocol):
    async def ensure(self, tenant: str, recorded: Mapping[str, Any]) -> Any:
        """Create the resource unless it exists, and return the identifiers to record."""
        ...

    async def release(self, tenant: str, identifiers: Any) -> None: ...


class AccessBackend(Backend, Protocol):
    async def set_blocked(self, tenant: str, blocked: bool, identifiers: Any) -> None: ...


class PolicyBackend(Backend, Protocol):
    async def refresh_policy(self, tenant: str, identifiers: Any) -> None: ...


class SubscriptionBackend(Backend, Protocol):
    async def sync_subscriptions(
        self, tenant: str, identifiers: Any, addresses: list[str]
    ) -> dict[str, list[str]]: ...


@dataclass(frozen=True)
class LifecycleAudit:
    tenant: str
    operation: str
    actor: str
    channel: str
    workflow_id: str
    record_version: str
    state: str
    approvers: list[str]
    approval_principals: list[str]
    required: int


class Operations(Protocol):
    async def rollout(self, tenant: str) -> None: ...

    async def teardown(self, tenant: str) -> None: ...

    async def workflow_pollers(self, tenant: str) -> int: ...

    async def apply_team_limits(self, tenant: str) -> None: ...

    async def pause_schedules(self, tenant: str, actor: str) -> None: ...

    async def resume_schedules(self, tenant: str, actor: str) -> None: ...

    async def signal_runs(self, tenant: str, state: TenantRunState) -> None: ...

    async def terminate_runs(self, tenant: str, actor: str) -> None: ...

    async def revoke_service_key(self, tenant: str) -> None: ...

    async def purge_data(self, tenant: str) -> None: ...

    async def audit(self, event: LifecycleAudit) -> None: ...


@contextmanager
def _refusals() -> Iterator[None]:
    try:
        yield
    except StaleRecordError:
        raise
    except RegistryError as exc:
        raise ApplicationError(str(exc), type=model.REFUSED, non_retryable=True) from exc


def _refuse(message: str) -> ApplicationError:
    return ApplicationError(message, type=model.REFUSED, non_retryable=True)


class TenantAdminActivities:
    def __init__(
        self,
        *,
        registry: RegistryStore,
        platform: Platform,
        account_id: str,
        backends: Mapping[str, Backend],
        operations: Operations,
        approvers: int,
        poll_interval: float = 15.0,
        poller_timeout: float = 600.0,
    ) -> None:
        self._registry = registry
        self._platform = platform
        self._account_id = account_id
        self._backends = dict(backends)
        self._operations = operations
        self._approvers = approvers
        self._poll_interval = poll_interval
        self._poller_timeout = poller_timeout

    def all(self) -> list[Callable[..., Any]]:
        return [
            self.begin_operation,
            self.provision_resource,
            self.release_resource,
            self.set_resource_access,
            self.refresh_policy,
            self.sync_alert_subscriptions,
            self.update_settings,
            self.check_purgeable,
            self.destruction_approvers,
            self.apply_team_limits,
            self.rollout,
            self.teardown,
            self.await_workflow_poller,
            self.pause_schedules,
            self.resume_schedules,
            self.signal_runs,
            self.terminate_runs,
            self.revoke_service_key,
            self.purge_data,
            self.finish_operation,
            self.break_lease,
        ]

    async def _read(self, tenant: str) -> StoredRecord:
        stored = await asyncio.to_thread(self._registry.read, tenant)
        if stored is None:
            raise _refuse(f"the registry holds no record for tenant {tenant}")
        return stored

    @activity.defn(name="begin_operation")
    async def begin_operation(self, request: model.BeginRequest) -> str:
        """Take the tenant's lease for the operation and move its states, creating the record of
        a tenant being onboarded."""
        tenant, holder = request.tenant, request.holder
        with _refusals():
            if request.operation == model.ONBOARD:
                upload_identity = self._upload_identity(request)
                stored = await asyncio.to_thread(self._registry.read, tenant)
                if stored is None:
                    record = TenantRecord.from_dict(
                        {"name": tenant, "description": request.description or f"{tenant} tenant"}
                    )
                    stored = await asyncio.to_thread(
                        self._registry.create, record, self._platform, holder=holder
                    )
                elif stored.record.is_tombstone:
                    raise _refuse(
                        f"tenant {tenant} is a tombstone in state {stored.record.desired_state}, "
                        "and a removed tenant name is never reused"
                    )
                recorded = stored.record.resources
                if (
                    model.UPLOAD_ACCESS in recorded
                    and recorded.get(UPLOAD_IDENTITY) != upload_identity
                ):
                    raise _refuse(
                        f"tenant {tenant} already has an upload role for another upload identity"
                    )
                stored = await asyncio.to_thread(
                    self._registry.record_resources,
                    tenant,
                    {UPLOAD_IDENTITY: upload_identity},
                    holder=holder,
                )
                changes: dict[str, Any] = {}
                if not stored.record.mcp_gateway_host and self._platform.mcp_gateway_domain:
                    changes["mcp_gateway_host"] = (
                        f"mcp-{tenant}.{self._platform.mcp_gateway_domain}"
                    )
                settings = {**stored.record.settings, **request.settings}
                if settings != stored.record.settings:
                    changes["settings"] = settings
                if changes:
                    stored = await asyncio.to_thread(
                        self._registry.update,
                        stored,
                        replace(stored.record, **changes),
                        self._platform,
                        holder=holder,
                    )
                return stored.version_id
            stored = await self._read(tenant)
            if request.operation == model.PURGE:
                require_removed(stored.record)
            stored = await asyncio.to_thread(
                self._registry.set_state,
                tenant,
                holder=holder,
                desired=State(request.desired) if request.desired else None,
                observed=State(request.observed) if request.observed else None,
            )
            return stored.version_id

    def _upload_identity(self, request: model.BeginRequest) -> dict[str, Any]:
        """Return the record form of the onboarding's upload identity, or refuse an identity the
        upload role's trust policy would refuse."""
        identity = request.upload_identity
        if identity is None:
            raise _refuse(f"the onboarding of tenant {request.tenant} names no upload identity")
        try:
            upload_trust_policy(
                identity, name_prefix=self._platform.name_prefix, account_id=self._account_id
            )
        except UploadIdentityError as exc:
            raise _refuse(f"tenant {request.tenant}: {exc}") from exc
        return upload_identity_record(identity)

    @activity.defn(name="provision_resource")
    async def provision_resource(self, step: model.ResourceStep) -> bool:
        """Create the resource unless the record names it, and record what was created."""
        recorded = (await self._read(step.tenant)).record.resources
        if step.resource in recorded:
            return False
        identifiers = await self._backends[step.resource].ensure(step.tenant, recorded)
        with _refusals():
            await asyncio.to_thread(
                self._registry.record_resources,
                step.tenant,
                {step.resource: identifiers},
                holder=step.holder,
            )
        return True

    @activity.defn(name="release_resource")
    async def release_resource(self, step: model.ResourceStep) -> bool:
        recorded = (await self._read(step.tenant)).record.resources
        if step.resource not in recorded:
            return False
        await self._backends[step.resource].release(step.tenant, recorded[step.resource])
        with _refusals():
            await asyncio.to_thread(
                self._registry.record_resources,
                step.tenant,
                {step.resource: None},
                holder=step.holder,
            )
        return True

    @activity.defn(name="set_resource_access")
    async def set_resource_access(self, step: model.AccessStep) -> None:
        recorded = (await self._read(step.tenant)).record.resources
        backend = cast(AccessBackend, self._backends[step.resource])
        await backend.set_blocked(step.tenant, step.blocked, recorded.get(step.resource))

    @activity.defn(name="refresh_policy")
    async def refresh_policy(self, step: model.ResourceStep) -> bool:
        """Put the current resource policy on the recorded resource, if the record names it."""
        recorded = (await self._read(step.tenant)).record.resources
        if step.resource not in recorded:
            return False
        backend = cast(PolicyBackend, self._backends[step.resource])
        await backend.refresh_policy(step.tenant, recorded[step.resource])
        return True

    @activity.defn(name="sync_alert_subscriptions")
    async def sync_alert_subscriptions(self, step: model.TenantStep) -> dict[str, list[str]]:
        """Subscribe the tenant's alert topic to its ALERT_EMAIL_TO, if the record names a topic."""
        from services.tenant_admin.aws import alert_addresses

        record = (await self._read(step.tenant)).record
        topic = record.resources.get(model.ALERT_TOPIC)
        if topic is None:
            return {"subscribed": [], "unsubscribed": []}
        backend = cast(SubscriptionBackend, self._backends[model.ALERT_TOPIC])
        return await backend.sync_subscriptions(
            step.tenant, topic, alert_addresses(record.settings)
        )

    @activity.defn(name="update_settings")
    async def update_settings(self, step: model.SettingsStep) -> str:
        stored = await self._read(step.tenant)
        settings = dict(stored.record.settings)
        for name, value in step.settings.items():
            if value:
                settings[name] = value
            else:
                settings.pop(name, None)
        record = replace(
            stored.record,
            description=step.description or stored.record.description,
            settings=settings,
        )
        with _refusals():
            written = await asyncio.to_thread(
                self._registry.update, stored, record, self._platform, holder=step.holder
            )
        return written.version_id

    @activity.defn(name="check_purgeable")
    async def check_purgeable(self, step: model.TenantStep) -> None:
        stored = await self._read(step.tenant)
        with _refusals():
            require_removed(stored.record)

    @activity.defn(name="destruction_approvers")
    async def destruction_approvers(self) -> int:
        return self._approvers

    @activity.defn(name="apply_team_limits")
    async def apply_team_limits(self, step: model.TenantStep) -> None:
        await self._operations.apply_team_limits(step.tenant)

    @activity.defn(name="rollout")
    async def rollout(self, step: model.TenantStep) -> None:
        await self._operations.rollout(step.tenant)

    @activity.defn(name="teardown")
    async def teardown(self, step: model.TenantStep) -> None:
        await self._operations.teardown(step.tenant)

    @activity.defn(name="await_workflow_poller")
    async def await_workflow_poller(self, step: model.TenantStep) -> int:
        """Wait until a workflow worker polls the tenant's run queue in its namespace."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._poller_timeout
        while True:
            pollers = await self._operations.workflow_pollers(step.tenant)
            if pollers:
                return pollers
            activity.heartbeat()
            if loop.time() >= deadline:
                raise ApplicationError(
                    f"no workflow worker polls the run queue of {tenant_namespace(step.tenant)} yet"
                )
            await asyncio.sleep(self._poll_interval)

    @activity.defn(name="pause_schedules")
    async def pause_schedules(self, step: model.TenantStep) -> None:
        await self._operations.pause_schedules(step.tenant, step.actor)

    @activity.defn(name="resume_schedules")
    async def resume_schedules(self, step: model.TenantStep) -> None:
        await self._operations.resume_schedules(step.tenant, step.actor)

    @activity.defn(name="signal_runs")
    async def signal_runs(self, step: model.TenantStep) -> None:
        await self._operations.signal_runs(step.tenant, TenantRunState(step.state))

    @activity.defn(name="terminate_runs")
    async def terminate_runs(self, step: model.TenantStep) -> None:
        await self._operations.terminate_runs(step.tenant, step.actor)

    @activity.defn(name="revoke_service_key")
    async def revoke_service_key(self, step: model.TenantStep) -> None:
        await self._operations.revoke_service_key(step.tenant)

    @activity.defn(name="purge_data")
    async def purge_data(self, step: model.TenantStep) -> None:
        await self._operations.purge_data(step.tenant)

    @activity.defn(name="break_lease")
    async def break_lease(self, request: model.TenantRequest) -> str:
        """Clear the tenant's lease whoever holds it, audit the break, and return the holder."""
        with _refusals():
            holder = await asyncio.to_thread(self._registry.break_lease, request.tenant)
        stored = await self._read(request.tenant)
        await self._operations.audit(
            LifecycleAudit(
                tenant=request.tenant,
                operation=model.BREAK_LEASE,
                actor=request.actor,
                channel=request.channel,
                workflow_id=activity.info().workflow_id or "",
                record_version=stored.version_id,
                state=stored.record.observed_state.value,
                approvers=[],
                approval_principals=[],
                required=0,
            )
        )
        return holder or ""

    @activity.defn(name="finish_operation")
    async def finish_operation(self, request: model.FinishRequest) -> str:
        """Record the observed state, release the lease, and audit the operation."""
        with _refusals():
            stored = await asyncio.to_thread(
                self._registry.set_state,
                request.tenant,
                holder=request.holder,
                observed=State(request.observed) if request.observed else None,
                release=True,
            )
        state = stored.record.observed_state.value
        await self._operations.audit(
            LifecycleAudit(
                tenant=request.tenant,
                operation=request.operation,
                actor=request.actor,
                channel=request.channel,
                workflow_id=request.holder,
                record_version=stored.version_id,
                state=state,
                approvers=[approval.administrator for approval in request.approvals],
                approval_principals=[approval.principal for approval in request.approvals],
                required=request.required,
            )
        )
        return state
