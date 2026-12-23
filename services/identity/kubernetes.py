"""Verify a pod's projected service account token with a Kubernetes TokenReview.

A caller presents the token its pod mounts for the service's audience, and the service asks the
Kubernetes API server to review it with the service's own service account credentials. Every
token is reviewed, and no review result is reused. The reviewed service account names the
caller. Its namespace names the tenant and the namespace role, and the service's table of
service accounts per namespace role decides whether the caller is admitted. Each workload runs as
its own service account, so the pod name is not part of the identity.
"""

from __future__ import annotations

import os
import ssl
from collections.abc import Callable, Collection, Mapping
from enum import StrEnum
from pathlib import Path
from typing import Any

import httpx

from services.http_front_door import bearer_header
from services.identity import IdentityRefused, IdentityUnavailable, Principal
from services.orchestration.task_queues import TENANT_NAME

SERVICE_ACCOUNT_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
REVIEW_PATH = "/apis/authentication.k8s.io/v1/tokenreviews"
REVIEW_TIMEOUT_SECONDS = 3.0

SERVICE_ACCOUNT_USER_PREFIX = "system:serviceaccount:"
POD_UID_EXTRA = "authentication.kubernetes.io/pod-uid"
PLATFORM_NAMESPACE = "agentic-dev-platform"
TENANT_NAMESPACE_PREFIX = "tenant-"
REVIEW_NAMESPACE_SUFFIX = "-review"

TokenReview = Callable[[str], Mapping[str, Any]]


class NamespaceRole(StrEnum):
    PLATFORM = "platform"
    WORKER = "worker"
    REVIEW = "review"


ServiceAccounts = Mapping[NamespaceRole, Collection[str]]


def in_cluster_client(credentials_dir: Path = SERVICE_ACCOUNT_DIR) -> httpx.Client:
    """Return a client of this cluster's API server that verifies it with the pod's CA."""
    host = os.environ["KUBERNETES_SERVICE_HOST"]
    port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
    authority = f"[{host}]" if ":" in host else host
    return httpx.Client(
        base_url=f"https://{authority}:{port}",
        verify=ssl.create_default_context(cafile=credentials_dir / "ca.crt"),
        timeout=REVIEW_TIMEOUT_SECONDS,
    )


class KubernetesTokenReview:
    """Review a token for one audience with this pod's service account credentials.

    The own token is read on every review, because the kubelet replaces the projected file
    before it expires.
    """

    def __init__(
        self, client: httpx.Client, audience: str, *, credentials_dir: Path = SERVICE_ACCOUNT_DIR
    ) -> None:
        self._client = client
        self._audience = audience
        self._own_token = credentials_dir / "token"

    def __call__(self, token: str) -> Mapping[str, Any]:
        """Return the review's status for the service's audience."""
        review = {
            "apiVersion": "authentication.k8s.io/v1",
            "kind": "TokenReview",
            "spec": {"token": token, "audiences": [self._audience]},
        }
        try:
            own_token = self._own_token.read_text(encoding="utf-8").strip()
            response = self._client.post(REVIEW_PATH, json=review, headers=bearer_header(own_token))
        except (OSError, httpx.HTTPError) as exc:
            raise IdentityUnavailable(
                f"the TokenReview request failed: {type(exc).__name__}"
            ) from exc
        if not response.is_success:
            raise IdentityUnavailable(f"the TokenReview request returned {response.status_code}")
        try:
            status = response.json().get("status")
        except ValueError, AttributeError:
            status = None
        if not isinstance(status, Mapping):
            raise IdentityUnavailable("the TokenReview response has no status")
        return status


class ServiceAccountIdentity:
    """Name the tenant and workload of a reviewed service account the table admits.

    A service account of a tenant role yields its tenant, which must be one the service serves.
    A service account of the platform namespace yields a platform principal.
    """

    def __init__(
        self,
        review: TokenReview,
        audience: str,
        accounts: ServiceAccounts,
        tenants: Collection[str],
    ) -> None:
        self._review = review
        self._audience = audience
        self._accounts = {role: frozenset(names) for role, names in accounts.items()}
        self._tenants = frozenset(tenants)

    def principal(self, token: str) -> Principal:
        status = self._review(token)
        if status.get("authenticated") is not True:
            raise IdentityRefused("the token is not authenticated")
        if self._audience not in (status.get("audiences") or ()):
            raise IdentityRefused("the review does not carry the service's audience")
        user = status.get("user") or {}
        username = str(user.get("username") or "")
        if not username.startswith(SERVICE_ACCOUNT_USER_PREFIX):
            raise IdentityRefused("the caller is not a service account")
        if not _single((user.get("extra") or {}).get(POD_UID_EXTRA)):
            raise IdentityRefused("the token is not bound to a pod")
        namespace, _, account = username.removeprefix(SERVICE_ACCOUNT_USER_PREFIX).partition(":")
        role, tenant = self._namespace(namespace)
        if account not in self._accounts.get(role, frozenset()):
            raise IdentityRefused("the service account is not one the service admits")
        return Principal(account, tenant)

    def _namespace(self, namespace: str) -> tuple[NamespaceRole, str | None]:
        if namespace == PLATFORM_NAMESPACE:
            return NamespaceRole.PLATFORM, None
        if not namespace.startswith(TENANT_NAMESPACE_PREFIX):
            raise IdentityRefused("the caller's namespace is not a platform or tenant namespace")
        tenant = namespace.removeprefix(TENANT_NAMESPACE_PREFIX)
        role = NamespaceRole.WORKER
        if tenant.endswith(REVIEW_NAMESPACE_SUFFIX):
            tenant, role = tenant.removesuffix(REVIEW_NAMESPACE_SUFFIX), NamespaceRole.REVIEW
        if not TENANT_NAME.fullmatch(tenant) or tenant not in self._tenants:
            raise IdentityRefused("the caller's namespace is not a served tenant's namespace")
        return role, tenant


def _single(values: object) -> str:
    if isinstance(values, list) and len(values) == 1 and isinstance(values[0], str):
        return values[0]
    return ""
