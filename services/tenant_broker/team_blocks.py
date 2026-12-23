"""The management routes that block and unblock a tenant's LiteLLM team.

A blocked team refuses every call of every key on it, the tenant service key and each run key
included, so a disabled tenant spends nothing while its runs are parked. Only the management
plane calls these routes, each with the body {"tenant": <tenant>}:

- /v1/team-blocks blocks the tenant's team.
- /v1/team-unblocks unblocks it.

BrokerService registers both as management routes, with the tenant name check it applies to every
management route.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import structlog

from services.identity import Principal
from services.integration.litellm_admin import LiteLLMAdminClient

TEAM_BLOCKS_PATH = "/v1/team-blocks"
TEAM_UNBLOCKS_PATH = "/v1/team-unblocks"

log = structlog.get_logger("tenant-broker")

Action = Callable[[Principal, Mapping[str, Any]], Awaitable[Mapping[str, Any]]]


def team_block(
    admin: LiteLLMAdminClient, tenant_of: Callable[[Mapping[str, Any]], str], *, blocked: bool
) -> Action:
    """Return the route action that sets the blocked flag of the body's tenant's team."""

    async def action(principal: Principal, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        tenant = tenant_of(payload)
        await admin.update_team(tenant, {"blocked": blocked})
        log.info("tenant_broker_team_blocked", tenant=tenant, blocked=blocked)
        return {"team_id": tenant, "blocked": blocked}

    return action
