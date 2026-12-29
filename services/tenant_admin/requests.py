"""Start a tenant lifecycle operation, approve a removal or purge, and decide a limit grant, for
the entry points that admit an administrator, the inbound webhook and the operator fallback.

A settings update names each setting as NAME=VALUE. settings_update refuses a name outside the
tenant settings before anything starts, and the registry refuses it again when the update writes
the record.

An operation's workflow ID is tenant-<tenant>-<operation>, so a repeated request, such as a Slack
retry or a second administrator's command, reaches the operation already running instead of
starting another. A request that carries an approval delivers it with the start. A limit grant
decision is the decide update of the request's LimitGrantDecisionWorkflow.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

from temporalio.client import Client, WorkflowHandle
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.service import RPCError, RPCStatusCode

from services.tenant_admin import APPROVAL_SIGNAL, TASK_QUEUE, model
from services.tenant_admin.limit_grants import (
    LimitDecision,
    LimitDecisionOutcome,
    LimitGrantDecisionWorkflow,
    LimitGrantRef,
    limit_workflow_id,
)
from services.tenant_admin.workflows import OPERATION_WORKFLOWS


def operation_of(workflow: Any) -> str:
    return next(name for name, defined in OPERATION_WORKFLOWS.items() if defined is workflow)


def workflow_id(operation: str, tenant: str) -> str:
    return f"tenant-{tenant}-{operation}"


def settings_update(pairs: Sequence[str]) -> dict[str, str]:
    """Read NAME=VALUE pairs into the settings of an update, where an empty value unsets the
    setting, or raise ValueError naming what the tenant settings refuse."""
    from scripts.tenant_registry import setting_problems

    settings: dict[str, str] = {}
    for pair in pairs:
        name, separator, value = pair.partition("=")
        if not separator or not name:
            raise ValueError(f"{pair} is not NAME=VALUE.")
        if name in settings:
            raise ValueError(f"{name} is named more than once.")
        settings[name] = value
    if not settings:
        raise ValueError("Name at least one setting as NAME=VALUE.")
    problems = setting_problems(settings, "the update")
    if problems:
        raise ValueError(
            " ".join(f"{problem[0].upper()}{problem[1:].rstrip('.')}." for problem in problems)
        )
    return settings


async def request_operation(
    client: Client,
    workflow: Any,
    request: model.OnboardRequest | model.TenantRequest | model.UpdateRequest,
    *,
    approval: model.Approval | None = None,
    task_queue: str = TASK_QUEUE,
) -> WorkflowHandle[Any, model.Outcome]:
    """Start the operation, or reach the one already running, and deliver the approval."""
    options: dict[str, Any] = {}
    if approval is not None:
        options = {"start_signal": APPROVAL_SIGNAL, "start_signal_args": [approval]}
    return await client.start_workflow(
        workflow.run,
        request,
        id=workflow_id(operation_of(workflow), request.tenant),
        task_queue=task_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        result_type=model.Outcome,
        **options,
    )


async def approve(client: Client, operation: str, tenant: str, approval: model.Approval) -> None:
    """Deliver an administrator's approval to the tenant's running removal or purge."""
    if operation not in (model.REMOVE, model.PURGE):
        raise ValueError(f"{operation} takes no approval")
    await client.get_workflow_handle(workflow_id(operation, tenant)).signal(
        APPROVAL_SIGNAL, approval
    )


async def decide_limit_grant(
    client: Client, decision: LimitDecision, *, task_queue: str = TASK_QUEUE
) -> LimitDecisionOutcome:
    """Deliver the decision to the request's decision workflow, starting it when none runs.

    A workflow that closed between the start and the update is started again once.
    """
    try:
        return await _decide(client, decision, task_queue)
    except RPCError as exc:
        if exc.status != RPCStatusCode.NOT_FOUND:
            raise
    return await _decide(client, decision, task_queue)


async def _decide(client: Client, decision: LimitDecision, task_queue: str) -> LimitDecisionOutcome:
    handle = await client.start_workflow(
        LimitGrantDecisionWorkflow.run,
        LimitGrantRef(decision.tenant, decision.request_id),
        id=limit_workflow_id(decision.tenant, decision.request_id),
        task_queue=task_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
    return cast(
        LimitDecisionOutcome,
        await handle.execute_update(LimitGrantDecisionWorkflow.decide, decision),
    )
