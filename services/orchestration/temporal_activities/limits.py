"""Temporal activities that read a run's limits and usage and the tenant's period budget.

read_run_budget runs as a local activity of the workflow worker, a platform process, so the
limits and usage a run is held to come from the tenant broker and LiteLLM rather than from a
tenant process. The tenant is the one whose namespace runs the workflow.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass

from temporalio import activity
from temporalio.exceptions import ApplicationError


@dataclass
class RunLimits:
    max_cost_usd: float
    max_llm_calls: int
    max_tokens: int


@dataclass
class RunUsage:
    cost_usd: float = 0.0
    llm_calls: int = 0
    tokens: int = 0
    cache_read_tokens: int = 0


RUN_LIMITS_QUERY = "run_limits"
RUN_LIMIT_FIELDS = {
    "IMPLEMENTATION_MAX_COST_USD": "max_cost_usd",
    "IMPLEMENTATION_MAX_LLM_CALLS": "max_llm_calls",
    "IMPLEMENTATION_MAX_TOKENS": "max_tokens",
}


@dataclass
class RunBudget:
    limits: RunLimits
    usage: RunUsage
    configured: RunLimits | None = None
    """The limits the broker applied the grants to, before any grant."""


@dataclass
class RunBudgetRequest:
    execution_id: str
    configured: RunLimits | None = None
    """The limits the run pinned at its start, which the broker applies the grants to in place
    of its current settings."""


@dataclass
class RunLimitsState:
    """A run's pinned limits, and the limits with grants it last read."""

    configured: RunLimits | None = None
    effective: RunLimits | None = None


@activity.defn
async def read_run_budget(req: RunBudgetRequest) -> RunBudget:
    """Return the run's limits with its grants applied, the limits before the grants, and the
    usage LiteLLM recorded for its key."""
    from services.orchestration.task_queues import TENANT_NAMESPACE_PREFIX
    from services.tenant_broker.client import BrokerRefused, workflow_client

    namespace = activity.info().workflow_namespace or ""
    if not namespace.startswith(TENANT_NAMESPACE_PREFIX):
        raise ApplicationError(
            f"the workflow runs in namespace {namespace}, which is no tenant's",
            type="NotATenantRun",
            non_retryable=True,
        )
    tenant = namespace.removeprefix(TENANT_NAMESPACE_PREFIX)
    try:
        budget = await workflow_client().run_budget(
            tenant, req.execution_id, configured=asdict(req.configured) if req.configured else None
        )
    except BrokerRefused as exc:
        raise ApplicationError(
            str(exc), type="BrokerRefused", non_retryable=400 <= exc.status < 500
        ) from None
    return RunBudget(
        limits=RunLimits(
            max_cost_usd=budget.max_cost_usd,
            max_llm_calls=budget.max_llm_calls,
            max_tokens=budget.max_tokens,
        ),
        usage=RunUsage(
            cost_usd=budget.cost_usd,
            llm_calls=budget.llm_calls,
            tokens=budget.tokens,
            cache_read_tokens=budget.cache_read_tokens,
        ),
        configured=_run_limits(budget.configured) if budget.configured else None,
    )


def _run_limits(limits: Mapping[str, float | int]) -> RunLimits:
    return RunLimits(
        max_cost_usd=float(limits["max_cost_usd"]),
        max_llm_calls=int(limits["max_llm_calls"]),
        max_tokens=int(limits["max_tokens"]),
    )


@dataclass
class TenantBudgetState:
    spent: bool
    usage: str = ""
    spend: float = 0.0


@dataclass
class TenantBudgetRequest:
    execution_id: str


@activity.defn
async def read_tenant_budget(req: TenantBudgetRequest) -> TenantBudgetState:
    """Return whether the tenant's period budget, with its period grants, is spent."""
    from scripts.config import get_settings

    from services.orchestration.limit_grants import PostgresLimitGrants
    from services.orchestration.tenant_jobs import read_period_budget

    budget = await read_period_budget(get_settings(), grants=PostgresLimitGrants())
    if budget is None or not budget.spent:
        return TenantBudgetState(spent=False)
    return TenantBudgetState(spent=True, usage=budget.usage, spend=budget.spend)


@dataclass
class PeriodAlertThread:
    channel: str = ""
    ts: str = ""
    reason: str = ""
    """Why the park posts at the top level, or empty for a reply in the period alert's thread."""


@activity.defn
async def period_alert_thread(req: TenantBudgetRequest) -> PeriodAlertThread:
    """Return the Slack post of the spent period's alert, posting the alert once when no intake
    pass has yet."""
    from scripts.config import get_settings

    from services.coordination.idempotency import PostgresSideEffectLedger
    from services.orchestration.limit_grants import PostgresLimitGrants
    from services.orchestration.tenant_jobs import (
        ensure_period_alert,
        read_period_budget,
        send_period_alert,
    )

    settings = get_settings()
    grants = PostgresLimitGrants()
    budget = await read_period_budget(settings, grants=grants)
    if budget is None or not budget.spent:
        return PeriodAlertThread(reason="the period budget was not spent when the run parked")
    post = await ensure_period_alert(
        PostgresSideEffectLedger(),
        settings.tenant.strip(),
        budget,
        lambda spent: send_period_alert(settings, spent, grants=grants),
    )
    return PeriodAlertThread(channel=post.channel, ts=post.ts, reason=post.reason)
