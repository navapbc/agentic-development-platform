"""The management plane's client of the tenant broker, the only way it reaches LiteLLM.

It presents a token of the management workload for the broker's audience. On ECS that is an AWS
outbound web identity token, whose subject is the tenant-admin task role the broker lists in
TENANT_ADMIN_ROLE_ARNS. In the local stack it is a local issuer token.
"""

from __future__ import annotations

from collections.abc import Callable

from scripts.config import Settings

from services.tenant_admin import WORKLOAD
from services.tenant_broker import SERVICE_ACCOUNT_AUDIENCE
from services.tenant_broker.client import TenantBrokerClient
from services.tenant_broker.team_blocks import TEAM_BLOCKS_PATH, TEAM_UNBLOCKS_PATH


class ManagementBroker(TenantBrokerClient):
    async def block_team(self, tenant: str) -> None:
        await self._post(TEAM_BLOCKS_PATH, {"tenant": tenant})

    async def unblock_team(self, tenant: str) -> None:
        await self._post(TEAM_UNBLOCKS_PATH, {"tenant": tenant})


def management_token(local_issuer_key: str) -> Callable[[], str]:
    """Return the token source of the management workload, the local issuer when its key is
    set and the AWS outbound web identity issuer otherwise."""
    if local_issuer_key:
        from services.identity.local_issuer import LocalIssuer

        issuer = LocalIssuer(local_issuer_key)
        return lambda: issuer.token(WORKLOAD, SERVICE_ACCOUNT_AUDIENCE)
    from services.temporal_client import WebIdentityToken

    return WebIdentityToken(SERVICE_ACCOUNT_AUDIENCE).token


def management_broker(settings: Settings, local_issuer_key: str) -> ManagementBroker:
    """Return the broker client at TENANT_BROKER_URL, which verifies the broker with
    TENANT_BROKER_CA_FILE when set and with the platform image's trust store otherwise."""
    if not settings.tenant_broker_url:
        raise SystemExit("the management plane reaches the tenant broker at TENANT_BROKER_URL")
    return ManagementBroker(
        settings.tenant_broker_url,
        management_token(local_issuer_key),
        verify=settings.tenant_broker_ca_file or True,
    )
