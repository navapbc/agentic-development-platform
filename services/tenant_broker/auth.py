"""The verified identity of a caller of the tenant broker.

A tenant pod presents its projected service account token for the broker's audience, which a
TokenReview verifies, and its namespace names its tenant. No platform service account is
admitted. The management plane presents a token of a platform issuer, the AWS outbound web
identity issuer or the local issuer, whose verifier names the workload. The token's issuer claim
only selects the verifier, which checks the token in full.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from typing import Protocol

from services.identity import IdentityRefused, Principal
from services.identity.jws import parse
from services.identity.kubernetes import NamespaceRole, ServiceAccountIdentity, TokenReview
from services.tenant_broker import SERVICE_ACCOUNT_AUDIENCE

BROKER_ACCOUNTS = {
    NamespaceRole.WORKER: frozenset({"activity-worker", "mcp-gateway"}),
    NamespaceRole.REVIEW: frozenset({"review-worker"}),
}


class PlatformVerifier(Protocol):
    def principal(self, token: str) -> Principal: ...


class CallerIdentity:
    """Name the caller of a token. ``tenants`` answers the active tenants on every call, so a
    tenant onboarded or disabled since the broker started is admitted or refused at once."""

    def __init__(
        self,
        *,
        review: TokenReview,
        tenants: Callable[[], Collection[str]],
        platform: Mapping[str, PlatformVerifier],
    ) -> None:
        self._review = review
        self._tenants = tenants
        self._platform = dict(platform)

    def principal(self, token: str) -> Principal:
        try:
            issuer = parse(token).claims.get("iss")
        except IdentityRefused:
            issuer = None
        verifier = self._platform.get(issuer) if isinstance(issuer, str) else None
        if verifier is not None:
            return verifier.principal(token)
        identity = ServiceAccountIdentity(
            self._review, SERVICE_ACCOUNT_AUDIENCE, BROKER_ACCOUNTS, self._tenants()
        )
        return identity.principal(token)
