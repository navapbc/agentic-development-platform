"""The verified tenant of a caller of the coordination service.

A tenant's activity worker or MCP gateway presents the projected service account token its pod
mounts for the coordination audience, which a TokenReview verifies, and its namespace names its
tenant. No other workload is admitted, a platform workload included, because every coordination
record belongs to one tenant.
"""

from __future__ import annotations

from collections.abc import Callable, Collection

from services.identity import IdentityRefused
from services.identity.kubernetes import NamespaceRole, ServiceAccountIdentity, TokenReview

SERVICE_ACCOUNT_AUDIENCE = "coordination"
CREDENTIAL_FILE_SETTING = "COORDINATION_TOKEN_FILE"
COORDINATION_ACCOUNTS = {NamespaceRole.WORKER: frozenset({"activity-worker", "mcp-gateway"})}


class CoordinationAuthError(RuntimeError):
    """Raised when the client has no token to present or the service refuses it."""


class CallerIdentity:
    """Name the tenant of a token. ``tenants`` answers the active tenants on every call, so a
    tenant onboarded or disabled since the service started is admitted or refused at once."""

    def __init__(self, *, review: TokenReview, tenants: Callable[[], Collection[str]]) -> None:
        self._review = review
        self._tenants = tenants

    def tenant(self, token: str) -> str:
        identity = ServiceAccountIdentity(
            self._review, SERVICE_ACCOUNT_AUDIENCE, COORDINATION_ACCOUNTS, self._tenants()
        )
        tenant = identity.principal(token).tenant
        if not tenant:
            raise IdentityRefused("the caller is not a tenant workload")
        return tenant
