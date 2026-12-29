"""The management routes that block and unblock a tenant's LiteLLM team."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import httpx
from services.identity import Principal
from services.integration.litellm_admin import LiteLLMAdminClient
from services.tenant_broker import MANAGEMENT_WORKLOAD
from services.tenant_broker.team_blocks import team_block


async def test_blocking_and_unblocking_set_the_team_blocked_flag() -> None:
    updates: list[dict[str, object]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/team/update"
        updates.append(json.loads(request.content))
        return httpx.Response(200, json={})

    admin = LiteLLMAdminClient(
        "http://litellm.test", "master", transport=httpx.MockTransport(handle)
    )
    principal = Principal(MANAGEMENT_WORKLOAD)

    def tenant_of(payload: Mapping[str, Any]) -> str:
        return str(payload["tenant"])

    blocked = await team_block(admin, tenant_of, blocked=True)(principal, {"tenant": "beta"})
    unblocked = await team_block(admin, tenant_of, blocked=False)(principal, {"tenant": "beta"})

    assert updates == [
        {"team_id": "beta", "blocked": True},
        {"team_id": "beta", "blocked": False},
    ]
    assert blocked == {"team_id": "beta", "blocked": True}
    assert unblocked == {"team_id": "beta", "blocked": False}
