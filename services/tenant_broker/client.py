"""Client of the tenant broker, through which a tenant workload obtains its model keys and its
runs' external registry tokens, reads its budget, revokes a run key, and asks for image scans and
cache fills, the workflow worker reads a run's limits and usage, and the management plane applies
team limits and deletes keys and teams.

``token`` answers the caller's bearer token on every request. A tenant pod reads its projected
service account token for the broker's audience, which the kubelet rotates, so the file is read
for every request. The workflow worker presents an AWS outbound web identity token, or a local
issuer token in the local stack. The broker's certificate is verified with the trust ``verify``
names, the platform image's trust store by default, which holds the platform CA. TENANT_BROKER_URL
overrides the broker's in-cluster address.
"""

from __future__ import annotations

import os
import ssl
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from services.http_front_door import bearer_header
from services.integration.litellm_admin import TeamLimits
from services.tenant_broker import (
    BUDGET_PATH,
    CACHE_FILLS_PATH,
    IMAGE_SCANS_PATH,
    KEY_DELETIONS_PATH,
    PORT,
    REGISTRY_TOKENS_PATH,
    RUN_BUDGET_PATH,
    RUN_KEY_REVOCATIONS_PATH,
    RUN_KEYS_PATH,
    SERVICE_ACCOUNT_AUDIENCE,
    SERVICE_KEY_PATH,
    TEAM_DELETIONS_PATH,
    TEAM_LIMITS_PATH,
    WORKFLOW_WORKLOAD,
)
from services.tenant_broker.images import Finding

REQUEST_TIMEOUT_SECONDS = 30.0
BROKER_SERVICE = "tenant-broker"
BROKER_CREDENTIAL_FILE = "/var/run/secrets/tenant-broker/token"
BROKER_URL_SETTING = "TENANT_BROKER_URL"


class BrokerRefused(Exception):
    """The broker did not serve the request. ``error`` is the broker's error code, and is
    ``unreachable`` when the request did not reach the broker."""

    def __init__(self, status: int, error: str, reason: str) -> None:
        super().__init__(f"the tenant broker answered {status} {error}. {reason}")
        self.status = status
        self.error = error
        self.reason = reason


@dataclass(frozen=True)
class Budget:
    team_spend: float
    team_max_budget: float | None
    budget_duration: str | None
    budget_reset_at: str | None
    run_spend: float | None = None
    run_max_budget: float | None = None


@dataclass(frozen=True)
class RunBudget:
    max_cost_usd: float
    max_llm_calls: int
    max_tokens: int
    cost_usd: float
    llm_calls: int
    tokens: int
    cache_read_tokens: int
    configured: Mapping[str, float | int] | None = None
    """The limits the broker applied the grants to, as max_cost_usd, max_llm_calls, and
    max_tokens."""


def _run_limits(limits: Mapping[str, Any]) -> dict[str, float | int]:
    return {
        "max_cost_usd": float(limits["max_cost_usd"]),
        "max_llm_calls": int(limits["max_llm_calls"]),
        "max_tokens": int(limits["max_tokens"]),
    }


@dataclass(frozen=True)
class RegistryToken:
    token: str = field(repr=False)
    expires_in_seconds: int


@dataclass(frozen=True)
class ImageScan:
    state: str
    digest: str
    reason: str
    findings: tuple[Finding, ...]


def token_file(path: str | Path) -> Callable[[], str]:
    def read() -> str:
        return Path(path).read_text(encoding="utf-8").strip()

    return read


class TenantBrokerClient:
    def __init__(
        self,
        base_url: str,
        token: Callable[[], str],
        *,
        verify: ssl.SSLContext | str | bool = True,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if urlsplit(base_url).scheme != "https":
            raise ValueError("the tenant broker URL must be an https URL")
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._verify = verify
        self._timeout = timeout
        self._transport = transport

    async def run_key(self, execution_id: str) -> str:
        return str((await self._post(RUN_KEYS_PATH, {"execution_id": execution_id}))["key"])

    async def service_key(self, tenant: str = "") -> str:
        """Return the tenant service key, of the caller's own tenant unless the management plane
        names one."""
        body = {"tenant": tenant} if tenant else {}
        return str((await self._post(SERVICE_KEY_PATH, body))["key"])

    async def budget(self, execution_id: str = "") -> Budget:
        body = {"execution_id": execution_id} if execution_id else {}
        answer = await self._post(BUDGET_PATH, body)
        team = answer.get("team") or {}
        run = answer.get("run") or {}
        return Budget(
            team_spend=float(team.get("spend") or 0.0),
            team_max_budget=team.get("max_budget"),
            budget_duration=team.get("budget_duration"),
            budget_reset_at=team.get("budget_reset_at"),
            run_spend=run.get("spend"),
            run_max_budget=run.get("max_budget"),
        )

    async def revoke_run_key(self, execution_id: str) -> bool:
        answer = await self._post(RUN_KEY_REVOCATIONS_PATH, {"execution_id": execution_id})
        return bool(answer["deleted"])

    async def run_budget(
        self,
        tenant: str,
        execution_id: str,
        *,
        configured: Mapping[str, float | int] | None = None,
    ) -> RunBudget:
        """Return the run's limits and usage. ``configured`` names the limits the broker applies
        the grants to in place of its current settings."""
        body: dict[str, Any] = {"tenant": tenant, "execution_id": execution_id}
        if configured is not None:
            body["configured"] = _run_limits(configured)
        answer = await self._post(RUN_BUDGET_PATH, body)
        limits, usage = _run_limits(answer["limits"]), answer["usage"]
        base = answer.get("configured")
        return RunBudget(
            max_cost_usd=float(limits["max_cost_usd"]),
            max_llm_calls=int(limits["max_llm_calls"]),
            max_tokens=int(limits["max_tokens"]),
            cost_usd=float(usage["cost_usd"]),
            llm_calls=int(usage["llm_calls"]),
            tokens=int(usage["tokens"]),
            cache_read_tokens=int(usage["cache_read_tokens"]),
            configured=_run_limits(base) if base else None,
        )

    async def image_scan(self, image: str, arch: str, requested: str = "") -> ImageScan:
        body = {"image": image, "arch": arch, **({"requested": requested} if requested else {})}
        answer = await self._post(IMAGE_SCANS_PATH, body)
        return ImageScan(
            state=str(answer["state"]),
            digest=str(answer.get("digest") or ""),
            reason=str(answer.get("reason") or ""),
            findings=tuple(
                Finding(str(item["id"]), str(item["severity"]))
                for item in answer.get("findings") or []
            ),
        )

    async def registry_token(self, execution_id: str) -> RegistryToken:
        """Return a short-lived token of the external registry's bot user for the run."""
        answer = await self._post(REGISTRY_TOKENS_PATH, {"execution_id": execution_id})
        return RegistryToken(str(answer["token"]), int(answer["expires_in_seconds"]))

    async def fill_cache(self, image: str) -> None:
        await self._post(CACHE_FILLS_PATH, {"image": image})

    async def apply_team_limits(self, tenant: str, limits: TeamLimits) -> Mapping[str, Any]:
        body = {
            "tenant": tenant,
            "max_budget": limits.max_budget,
            "budget_duration": limits.budget_duration,
            "rpm_limit": limits.rpm_limit,
            "tpm_limit": limits.tpm_limit,
        }
        return (await self._post(TEAM_LIMITS_PATH, body))["applied"]

    async def delete_keys(
        self, tenant: str, execution_ids: Iterable[str], *, service_key: bool = False
    ) -> int:
        body = {"tenant": tenant, "execution_ids": list(execution_ids), "service_key": service_key}
        return int((await self._post(KEY_DELETIONS_PATH, body))["deleted"])

    async def delete_team(self, tenant: str) -> bool:
        return bool((await self._post(TEAM_DELETIONS_PATH, {"tenant": tenant}))["deleted"])

    async def _post(self, path: str, body: Mapping[str, Any]) -> dict[str, Any]:
        try:
            token = self._token()
        except OSError as exc:
            raise BrokerRefused(0, "unreachable", f"the token could not be read ({exc})") from None
        try:
            async with httpx.AsyncClient(
                verify=self._verify,
                timeout=self._timeout,
                transport=self._transport,
                follow_redirects=False,
            ) as client:
                response = await client.post(
                    self._base_url + path, json=dict(body), headers=bearer_header(token)
                )
        except httpx.HTTPError as exc:
            raise BrokerRefused(
                0, "unreachable", f"the tenant broker is unreachable ({type(exc).__name__})"
            ) from None
        try:
            answer = response.json()
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise BrokerRefused(response.status_code, "invalid_answer", "the answer is not JSON")
        if not response.is_success:
            raise BrokerRefused(
                response.status_code,
                str(answer.get("error") or "refused"),
                str(answer.get("reason") or ""),
            )
        return answer


def broker_url(namespace: str) -> str:
    """The broker's address, its Service in the platform namespace unless TENANT_BROKER_URL names
    another."""
    configured = os.environ.get(BROKER_URL_SETTING, "").strip()
    return configured or f"https://{BROKER_SERVICE}.{namespace}.svc.cluster.local:{PORT}"


def pod_client() -> TenantBrokerClient:
    """The client a tenant pod calls the broker with, presenting the projected token its
    Deployment mounts at BROKER_CREDENTIAL_FILE."""
    from scripts.config import get_settings

    return TenantBrokerClient(
        broker_url(get_settings().k8s_namespace), token_file(BROKER_CREDENTIAL_FILE)
    )


def workflow_client() -> TenantBrokerClient:
    """The client the workflow worker reads a run's budget with, which verifies the broker with
    TENANT_BROKER_CA_FILE when set and with the platform image's trust store otherwise.

    A local stack process signs a local issuer token with LOCAL_IDENTITY_ISSUER_KEY. An ECS task of
    the platform presents an AWS outbound web identity token for the broker's audience.
    """
    from scripts.config import get_settings

    from services import temporal_client
    from services.identity.local_issuer import ISSUER_KEY_SETTING, LocalIssuer

    settings = get_settings()
    url = broker_url(settings.k8s_namespace)
    verify = settings.tenant_broker_ca_file or True
    key = (temporal_client.process_values().get(ISSUER_KEY_SETTING) or "").strip()
    if key:
        issuer = LocalIssuer(key)
        return TenantBrokerClient(
            url, lambda: issuer.token(WORKFLOW_WORKLOAD, SERVICE_ACCOUNT_AUDIENCE), verify=verify
        )
    source = temporal_client.WebIdentityToken(SERVICE_ACCOUNT_AUDIENCE)
    return TenantBrokerClient(url, source.token, verify=verify)
