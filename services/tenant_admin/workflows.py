"""The tenant lifecycle workflows the management plane runs on the platform namespace.

Each workflow holds the tenant's registry lease for its run, under its own workflow ID, so two
operations never change one tenant at once. A removal or a purge first waits until the platform's
TENANT_DESTRUCTION_APPROVERS distinct administrators approve it, and an administrator who approves
twice counts once.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from services.tenant_admin import APPROVAL_SIGNAL, model
    from services.tenant_admin.administrators import RESOLVE_APPROVAL
    from services.tenant_admin.ci_bindings import CiBindingDecisionWorkflow
    from services.tenant_admin.limit_grants import LimitGrantDecisionWorkflow

_STEP = timedelta(minutes=10)
_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    maximum_interval=timedelta(minutes=2),
    maximum_attempts=10,
    non_retryable_error_types=[model.REFUSED],
)
_RUNS = timedelta(minutes=30)
_POLLER_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    maximum_interval=timedelta(seconds=30),
    maximum_attempts=3,
    non_retryable_error_types=[model.REFUSED],
)

ONBOARD_LATER_RESOURCES_PATCH = "tenant-onboard-verifier-role-and-webhook-secrets"
REMOVE_LATER_RESOURCES_PATCH = "tenant-remove-verifier-role-and-webhook-secrets"
PURGE_LATER_RESOURCES_PATCH = "tenant-purge-verifier-role-and-webhook-secrets"
ONBOARD_TICKET_FOLDER_PATCH = "tenant-onboard-platform-ticket-folder"
PURGE_TICKET_FOLDER_PATCH = "tenant-purge-platform-ticket-folder"
UPDATE_POLICY_REFRESH_PATCH = "tenant-update-resource-policy-refresh"
ONBOARD_ALERT_TOPIC_PATCH = "tenant-onboard-alert-topic"
UPDATE_ALERT_TOPIC_PATCH = "tenant-update-alert-topic"
PURGE_ALERT_TOPIC_PATCH = "tenant-purge-alert-topic"

ACTIVE = "active"
DISABLED = "disabled"
REMOVING = "removing"
REMOVED = "removed"
PURGED = "purged"


async def _step(activity: str, argument: Any, *, result_type: type | None = None) -> Any:
    return await workflow.execute_activity(
        activity,
        argument,
        start_to_close_timeout=_STEP,
        retry_policy=_RETRY,
        result_type=result_type,
    )


def _holder() -> str:
    return workflow.info().workflow_id


async def _finish(
    request: model.TenantRequest | model.OnboardRequest | model.UpdateRequest,
    operation: str,
    observed: str = "",
    approvals: list[model.Approval] | None = None,
    required: int = 0,
) -> model.Outcome:
    finish = model.FinishRequest(
        tenant=request.tenant,
        holder=_holder(),
        operation=operation,
        actor=request.actor,
        channel=request.channel,
        observed=observed,
        approvals=list(approvals or []),
        required=required,
    )
    state = await _step("finish_operation", finish, result_type=str)
    return model.Outcome(
        tenant=request.tenant,
        operation=operation,
        state=state,
        approvers=[approval.administrator for approval in approvals or []],
        required=required,
    )


async def _set_access(tenant: str, *, blocked: bool) -> None:
    order = model.ACCESS_RESOURCES if blocked else tuple(reversed(model.ACCESS_RESOURCES))
    for resource in order:
        await _step("set_resource_access", model.AccessStep(tenant, resource, blocked))


async def _signal_runs(tenant: str, state: str) -> None:
    await workflow.execute_activity(
        "signal_runs",
        model.TenantStep(tenant, state=state),
        start_to_close_timeout=_RUNS,
        retry_policy=_RETRY,
    )


async def _alert_topic(tenant: str) -> None:
    for resource in model.ALERT_TOPIC_RESOURCES:
        await _step("provision_resource", model.ResourceStep(tenant, resource, _holder()))
    await _step("sync_alert_subscriptions", model.TenantStep(tenant))


async def _release(tenant: str, resources: tuple[str, ...]) -> None:
    for resource in resources:
        await _step("release_resource", model.ResourceStep(tenant, resource, _holder()))


@workflow.defn(name="TenantOnboardWorkflow")
class TenantOnboardWorkflow:
    """Create every resource of the tenant, deploy it, and wait for a workflow worker to poll
    its namespace, which is when the tenant can run."""

    @workflow.run
    async def run(self, request: model.OnboardRequest) -> model.Outcome:
        await _step(
            "begin_operation",
            model.BeginRequest(
                tenant=request.tenant,
                holder=_holder(),
                operation=model.ONBOARD,
                description=request.description,
                upload_identity=request.upload_identity,
                settings=dict(request.settings),
            ),
        )
        for resource in model.ONBOARD_RESOURCES:
            await _step(
                "provision_resource", model.ResourceStep(request.tenant, resource, _holder())
            )
        if workflow.patched(ONBOARD_LATER_RESOURCES_PATCH):
            for resource in model.LATER_ONBOARD_RESOURCES:
                await _step(
                    "provision_resource", model.ResourceStep(request.tenant, resource, _holder())
                )
        if workflow.patched(ONBOARD_TICKET_FOLDER_PATCH):
            for resource in model.TICKET_FOLDER_RESOURCES:
                await _step(
                    "provision_resource", model.ResourceStep(request.tenant, resource, _holder())
                )
        if workflow.patched(ONBOARD_ALERT_TOPIC_PATCH):
            await _alert_topic(request.tenant)
        await workflow.execute_activity(
            "rollout",
            model.TenantStep(request.tenant),
            start_to_close_timeout=_RUNS,
            retry_policy=_RETRY,
        )
        await workflow.execute_activity(
            "await_workflow_poller",
            model.TenantStep(request.tenant),
            start_to_close_timeout=_RUNS,
            heartbeat_timeout=timedelta(minutes=2),
            retry_policy=_POLLER_RETRY,
        )
        return await _finish(request, model.ONBOARD, observed=ACTIVE)


@workflow.defn(name="TenantUpdateWorkflow")
class TenantUpdateWorkflow:
    @workflow.run
    async def run(self, request: model.UpdateRequest) -> model.Outcome:
        await _step(
            "begin_operation",
            model.BeginRequest(tenant=request.tenant, holder=_holder(), operation=model.UPDATE),
        )
        if workflow.patched(UPDATE_POLICY_REFRESH_PATCH):
            for resource in model.POLICY_RESOURCES:
                await _step(
                    "refresh_policy", model.ResourceStep(request.tenant, resource, _holder())
                )
        await _step(
            "update_settings",
            model.SettingsStep(request.tenant, _holder(), request.description, request.settings),
        )
        await _step("apply_team_limits", model.TenantStep(request.tenant))
        if workflow.patched(UPDATE_ALERT_TOPIC_PATCH):
            await _alert_topic(request.tenant)
        await workflow.execute_activity(
            "rollout",
            model.TenantStep(request.tenant),
            start_to_close_timeout=_RUNS,
            retry_policy=_RETRY,
        )
        return await _finish(request, model.UPDATE)


@workflow.defn(name="TenantDisableWorkflow")
class TenantDisableWorkflow:
    """Block the tenant's model team, database role, and Temporal namespace, pause its schedules,
    and scale it to zero before telling its runs, so no run can answer the signal."""

    @workflow.run
    async def run(self, request: model.TenantRequest) -> model.Outcome:
        await _step(
            "begin_operation",
            model.BeginRequest(
                tenant=request.tenant, holder=_holder(), operation=model.DISABLE, desired=DISABLED
            ),
        )
        await _set_access(request.tenant, blocked=True)
        await _step("pause_schedules", model.TenantStep(request.tenant, actor=request.actor))
        await workflow.execute_activity(
            "rollout",
            model.TenantStep(request.tenant),
            start_to_close_timeout=_RUNS,
            retry_policy=_RETRY,
        )
        await _signal_runs(request.tenant, DISABLED)
        return await _finish(request, model.DISABLE, observed=DISABLED)


@workflow.defn(name="TenantEnableWorkflow")
class TenantEnableWorkflow:
    @workflow.run
    async def run(self, request: model.TenantRequest) -> model.Outcome:
        await _step(
            "begin_operation",
            model.BeginRequest(
                tenant=request.tenant, holder=_holder(), operation=model.ENABLE, desired=ACTIVE
            ),
        )
        await _set_access(request.tenant, blocked=False)
        await workflow.execute_activity(
            "rollout",
            model.TenantStep(request.tenant),
            start_to_close_timeout=_RUNS,
            retry_policy=_RETRY,
        )
        await _signal_runs(request.tenant, ACTIVE)
        await _step("resume_schedules", model.TenantStep(request.tenant, actor=request.actor))
        return await _finish(request, model.ENABLE, observed=ACTIVE)


class _DestructionApprovals:
    """Collect approvals until TENANT_DESTRUCTION_APPROVERS distinct administrators approve.

    Each approval names the principal that approved. The administrator registry maps it to an
    administrator ID, so one person approving in Slack and through the operator fallback counts
    once, and a principal the registry does not name counts for nobody.
    """

    def __init__(self) -> None:
        self._approvals: dict[str, model.Approval] = {}
        self._received: list[model.Approval] = []
        self._required = 0

    @workflow.signal(name=APPROVAL_SIGNAL)
    def approve(self, approval: model.Approval) -> None:
        if approval.principal:
            self._received.append(approval)

    @workflow.query(name="approval_state")
    def approval_state(self) -> model.ApprovalState:
        return model.ApprovalState(approvers=sorted(self._approvals), required=self._required)

    def _met(self) -> bool:
        return 0 < self._required <= len(self._approvals)

    async def _approved(self) -> list[model.Approval]:
        self._required = await workflow.execute_activity(
            "destruction_approvers",
            start_to_close_timeout=_STEP,
            retry_policy=_RETRY,
            result_type=int,
        )
        while not self._met():
            await workflow.wait_condition(lambda: bool(self._received))
            while self._received:
                resolved = await workflow.execute_activity(
                    RESOLVE_APPROVAL,
                    self._received.pop(0),
                    start_to_close_timeout=_STEP,
                    retry_policy=_RETRY,
                    result_type=model.Approval,
                )
                if resolved.administrator:
                    self._approvals.setdefault(resolved.administrator, resolved)
        return sorted(self._approvals.values(), key=lambda approval: approval.administrator)


@workflow.defn(name="TenantRemoveWorkflow")
class TenantRemoveWorkflow(_DestructionApprovals):
    """Once approved, block the tenant as a disable does, close its runs, delete its service key,
    tear down its namespaces, and revoke its AWS identities. Its data stays until a purge."""

    @workflow.run
    async def run(self, request: model.TenantRequest) -> model.Outcome:
        approvals = await self._approved()
        await _step(
            "begin_operation",
            model.BeginRequest(
                tenant=request.tenant,
                holder=_holder(),
                operation=model.REMOVE,
                desired=REMOVED,
                observed=REMOVING,
            ),
        )
        await _set_access(request.tenant, blocked=True)
        await _step("pause_schedules", model.TenantStep(request.tenant, actor=request.actor))
        await workflow.execute_activity(
            "terminate_runs",
            model.TenantStep(request.tenant, actor=request.actor),
            start_to_close_timeout=_RUNS,
            retry_policy=_RETRY,
        )
        await _step("revoke_service_key", model.TenantStep(request.tenant))
        await workflow.execute_activity(
            "teardown",
            model.TenantStep(request.tenant),
            start_to_close_timeout=_RUNS,
            retry_policy=_RETRY,
        )
        await _release(request.tenant, model.REMOVE_RELEASES)
        if workflow.patched(REMOVE_LATER_RESOURCES_PATCH):
            await _release(request.tenant, model.LATER_RELEASES)
        return await _finish(request, model.REMOVE, REMOVED, approvals, self._required)


@workflow.defn(name="TenantPurgeWorkflow")
class TenantPurgeWorkflow(_DestructionApprovals):
    """Once approved, delete a removed tenant's operational data, model team, database role,
    namespace, secrets, keys, ticket store objects, and remaining AWS resources. Audit events and
    evidence stay."""

    @workflow.run
    async def run(self, request: model.TenantRequest) -> model.Outcome:
        await _step("check_purgeable", model.TenantStep(request.tenant))
        approvals = await self._approved()
        await _step(
            "begin_operation",
            model.BeginRequest(
                tenant=request.tenant, holder=_holder(), operation=model.PURGE, desired=PURGED
            ),
        )
        await workflow.execute_activity(
            "purge_data",
            model.TenantStep(request.tenant),
            start_to_close_timeout=_RUNS,
            retry_policy=_RETRY,
        )
        await _release(request.tenant, model.PURGE_RELEASES)
        if workflow.patched(PURGE_LATER_RESOURCES_PATCH):
            await _release(request.tenant, model.LATER_RELEASES)
        if workflow.patched(PURGE_TICKET_FOLDER_PATCH):
            await _release(request.tenant, model.TICKET_FOLDER_RESOURCES)
        if workflow.patched(PURGE_ALERT_TOPIC_PATCH):
            await _release(request.tenant, model.ALERT_TOPIC_RESOURCES)
        return await _finish(request, model.PURGE, PURGED, approvals, self._required)


@workflow.defn(name="TenantBreakLeaseWorkflow")
class TenantBreakLeaseWorkflow:
    """Clear the lease that a stopped or cancelled operation left on the tenant, so the next
    operation can begin before the lease expires."""

    @workflow.run
    async def run(self, request: model.TenantRequest) -> model.Outcome:
        holder = await _step("break_lease", request, result_type=str)
        return model.Outcome(tenant=request.tenant, operation=model.BREAK_LEASE, state=holder)


WORKFLOWS = (
    TenantOnboardWorkflow,
    TenantUpdateWorkflow,
    TenantDisableWorkflow,
    TenantEnableWorkflow,
    TenantRemoveWorkflow,
    TenantPurgeWorkflow,
    LimitGrantDecisionWorkflow,
    CiBindingDecisionWorkflow,
    TenantBreakLeaseWorkflow,
)
OPERATION_WORKFLOWS: dict[str, Any] = {
    model.ONBOARD: TenantOnboardWorkflow,
    model.UPDATE: TenantUpdateWorkflow,
    model.DISABLE: TenantDisableWorkflow,
    model.ENABLE: TenantEnableWorkflow,
    model.REMOVE: TenantRemoveWorkflow,
    model.PURGE: TenantPurgeWorkflow,
    model.BREAK_LEASE: TenantBreakLeaseWorkflow,
}
