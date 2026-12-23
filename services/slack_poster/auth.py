"""The tenant of a caller of the posting service, from a TokenReview of its projected token.

An activity worker of a served tenant posts for its tenant. A platform service account in the
platform namespace, the inbound webhook or the deployment-validate Job, is named PLATFORM_CALLER,
which the service admits only for administrator posts and reads of the groups
platform-escalation.yaml names. Every other service account, a tenant's MCP gateway included, is
refused. A caller presents the service account token that its pod mounts for the posting service
audience.

The management listener admits only the management plane, named MANAGEMENT_CALLER, whose token
the identity library verifies. No service account token passes it.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

import httpx

from services.identity import IdentityRefused as IdentityRefused
from services.identity import IdentityUnavailable, kubernetes
from services.identity.kubernetes import (
    SERVICE_ACCOUNT_DIR,
    NamespaceRole,
    ServiceAccountIdentity,
    TokenReview,
    in_cluster_client,
)
from services.slack_poster import SERVICE_ACCOUNT_AUDIENCE

PLATFORM_CALLER = "@platform"
WEB_IDENTITY_ISSUER_SETTING = "WEB_IDENTITY_ISSUER"
TENANT_ADMIN_ROLES_SETTING = "TENANT_ADMIN_ROLE_ARNS"
POSTING_ACCOUNTS = {
    NamespaceRole.WORKER: frozenset({"activity-worker"}),
    NamespaceRole.PLATFORM: frozenset({"inbound-webhook", "deployment-validate"}),
}

ReviewUnavailable = IdentityUnavailable


class KubernetesTokenReview(kubernetes.KubernetesTokenReview):
    """Review a token for the posting service audience."""

    def __init__(self, client: httpx.Client, *, credentials_dir: Path = SERVICE_ACCOUNT_DIR):
        super().__init__(client, SERVICE_ACCOUNT_AUDIENCE, credentials_dir=credentials_dir)

    @classmethod
    def in_cluster(cls, credentials_dir: Path = SERVICE_ACCOUNT_DIR) -> KubernetesTokenReview:
        return cls(in_cluster_client(credentials_dir), credentials_dir=credentials_dir)


class WorkerIdentity:
    """Name the tenant whose activity worker presented a token, or PLATFORM_CALLER for a
    platform service account, or refuse the token."""

    def __init__(self, review: TokenReview, tenants: Collection[str]) -> None:
        self._identity = ServiceAccountIdentity(
            review, SERVICE_ACCOUNT_AUDIENCE, POSTING_ACCOUNTS, tenants
        )

    def tenant(self, token: str) -> str:
        principal = self._identity.principal(token)
        return PLATFORM_CALLER if principal.tenant is None else principal.tenant


MANAGEMENT_CALLER = "@management"


class ManagementIdentity:
    """Admit only the management plane on the management listener, by an AWS outbound web
    identity token of a tenant-admin task role or, in the local stack, a local issuer token."""

    def __init__(self, verifiers: Mapping[str, Any]) -> None:
        self._verifiers = dict(verifiers)

    def tenant(self, token: str) -> str:
        from services.identity.jws import parse
        from services.tenant_broker import MANAGEMENT_WORKLOAD

        try:
            issuer = parse(token).claims.get("iss")
        except IdentityRefused:
            issuer = None
        verifier = self._verifiers.get(issuer) if isinstance(issuer, str) else None
        if verifier is None:
            raise IdentityRefused("the token's issuer is not one the management listener admits")
        if verifier.principal(token).workload != MANAGEMENT_WORKLOAD:
            raise IdentityRefused("the token names no management plane workload")
        return MANAGEMENT_CALLER


def management_verifiers(environ: Mapping[str, str]) -> dict[str, Any]:
    """The verifiers of the management plane's tokens that the posting service's settings
    configure: the local issuer under LOCAL_IDENTITY_ISSUER_KEY, and the AWS outbound issuer
    WEB_IDENTITY_ISSUER for the roles TENANT_ADMIN_ROLE_ARNS lists."""
    from services.identity.aws_web_identity import AwsWebIdentityVerifier
    from services.identity.local_issuer import ISSUER_KEY_SETTING, LOCAL_ISSUER, LocalIssuerVerifier
    from services.tenant_broker import MANAGEMENT_WORKLOAD

    verifiers: dict[str, Any] = {}
    if key := environ.get(ISSUER_KEY_SETTING, "").strip():
        verifiers[LOCAL_ISSUER] = LocalIssuerVerifier(
            key, SERVICE_ACCOUNT_AUDIENCE, {MANAGEMENT_WORKLOAD}
        )
    issuer = environ.get(WEB_IDENTITY_ISSUER_SETTING, "").strip()
    roles = {
        arn: MANAGEMENT_WORKLOAD
        for arn in (item.strip() for item in environ.get(TENANT_ADMIN_ROLES_SETTING, "").split(","))
        if arn
    }
    if issuer and roles:
        verifiers[issuer.rstrip("/")] = AwsWebIdentityVerifier(
            issuer, SERVICE_ACCOUNT_AUDIENCE, roles
        )
    return verifiers
