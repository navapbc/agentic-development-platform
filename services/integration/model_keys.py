"""The LiteLLM keys a tenant process presents, which the tenant broker issues.

A model call that belongs to a run presents the run's key, and any other call presents the tenant's
service key. Each key is held in process for KEY_CACHE_SECONDS, because the broker renews a run
key's expiry in LiteLLM on every issue.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from services.integration.litellm_admin import (
    RUN_MODEL_BUDGET_EXCEEDED,
    TENANT_MODEL_BUDGET_EXCEEDED,
    classify_budget_refusal,
)
from services.tenant_broker.client import BrokerRefused, Budget, TenantBrokerClient

KEY_CACHE_SECONDS = 120.0
# The proxy writes spend to its database in batches, every 10 seconds by default
# (general_settings.proxy_batch_write_at), so a refusal can precede the spend that caused it.
SPEND_SETTLE_INTERVAL_SECONDS = 5.0
SPEND_SETTLE_SECONDS = 20.0
_SERVICE_KEY = ""

log = logging.getLogger("model_keys")

_keys: dict[str, tuple[str, float]] = {}


def _broker() -> TenantBrokerClient:
    from services.tenant_broker.client import pod_client

    return pod_client()


async def _cached(name: str, issue: Callable[[], Awaitable[str]]) -> str:
    held = _keys.get(name)
    now = time.monotonic()
    if held is not None and held[1] > now:
        return held[0]
    key = await issue()
    _keys[name] = (key, now + KEY_CACHE_SECONDS)
    return key


async def run_key(execution_id: str) -> str:
    """Return the run's key, which the broker issues only for an execution of this tenant."""
    return await _cached(execution_id, lambda: _broker().run_key(execution_id))


async def service_key() -> str:
    """Return the tenant's service key, for model calls that belong to no run."""
    return await _cached(_SERVICE_KEY, lambda: _broker().service_key())


async def model_key(execution_id: str | None) -> str:
    return await run_key(execution_id) if execution_id else await service_key()


def _spent_reason(budget: Budget) -> str:
    if budget.run_max_budget is not None and float(budget.run_spend or 0.0) >= float(
        budget.run_max_budget
    ):
        return RUN_MODEL_BUDGET_EXCEEDED
    if budget.team_max_budget is not None and budget.team_spend >= float(budget.team_max_budget):
        return TENANT_MODEL_BUDGET_EXCEEDED
    return ""


async def budget_stop(
    execution_id: str,
    failure_text: str = "",
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> str:
    """Name the budget that refused the run's model calls, or return an empty string.

    Called after a sandbox conversation or a gate engine fails. A refusal message in the failure
    text decides it without asking the broker. Otherwise the spend the broker reads for the run
    key and the tenant team decides it. While neither reads as spent, the spend is read again
    every few seconds until the proxy's batched spend write has had time to land. A read the
    broker refuses reports no budget stop at once, so the failure keeps its original reason.
    """
    # The proxy refuses a call when the recorded spend plus the reserved worst-case cost of the
    # calls in flight passes the budget, so a refused run can still read as under budget.
    refused = classify_budget_refusal(failure_text)
    if refused:
        return refused
    waited = 0.0
    try:
        broker = _broker()
        while True:
            reason = _spent_reason(await broker.budget(execution_id))
            if reason or waited >= SPEND_SETTLE_SECONDS:
                return reason
            await sleep(SPEND_SETTLE_INTERVAL_SECONDS)
            waited += SPEND_SETTLE_INTERVAL_SECONDS
    except (BrokerRefused, TypeError, ValueError) as exc:
        log.warning("could not read the model budget of run %s (%s)", execution_id, exc)
    return ""


class RunModelAccess:
    """The run key resolution a gate engine uses."""

    async def key_for(self, execution_id: str) -> str:
        return await run_key(execution_id)

    async def budget_stop(self, execution_id: str, failure_text: str = "") -> str:
        return await budget_stop(execution_id, failure_text)
