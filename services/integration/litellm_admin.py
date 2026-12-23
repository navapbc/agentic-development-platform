"""LiteLLM admin API client and the per-run virtual keys that sandbox and gate pods present.

A pod that makes model calls receives a virtual key scoped to its run, owned by the tenant's
LiteLLM team, capped at the run budget, and expiring after the access TTL. The tenant broker issues
those keys with issue_run_key, and each tenant's service key with issue_tenant_service_key, and
derives both from MODEL_KEY_DERIVATION_SECRET, so a master key rotation changes no key. A key the
broker issues reaches the model routes only. revoke_run_model_key deletes a run key derived from the
master key.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, cast

import httpx
from observability.gateway import tenant_tag

RUN_MODEL_BUDGET_EXCEEDED = "run_model_budget_exceeded"
TENANT_MODEL_BUDGET_EXCEEDED = "tenant_model_budget_exceeded"
MODEL_BUDGET_REASONS = frozenset({RUN_MODEL_BUDGET_EXCEEDED, TENANT_MODEL_BUDGET_EXCEEDED})

_TIMEOUT_SECONDS = 15.0
_RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
_ATTEMPTS = 3
# Refusal message prefixes from litellm/proxy/auth/auth_checks.py and
# litellm/proxy/spend_tracking/budget_reservation.py in LiteLLM 1.109.1. Budget scopes the
# platform does not configure, such as TeamMember= or User=, are left unclassified.
_REFUSAL_REASONS = (
    ("Budget has been exceeded! Key=", RUN_MODEL_BUDGET_EXCEEDED),
    ("ExceededBudget: Key ", RUN_MODEL_BUDGET_EXCEEDED),
    ("Budget has been exceeded! Team=", TENANT_MODEL_BUDGET_EXCEEDED),
    ("ExceededBudget: Team=", TENANT_MODEL_BUDGET_EXCEEDED),
)
_RUN_KEY_PREFIX = "sk-run-"
_RUN_KEY_CONTEXT = "litellm-run-key:"
_SERVICE_KEY_PREFIX = "sk-tenant-"
_SERVICE_KEY_CONTEXT = "litellm-tenant-service-key:"
LLM_API_ROUTES = ("llm_api_routes",)
DERIVATION_KEY_SETTING = "MODEL_KEY_DERIVATION_SECRET"
_REDACTED = "<redacted>"
_MISSING = object()
_FAILED_REQUEST = "failure"

log = logging.getLogger("litellm_admin")


class LiteLLMAdminError(RuntimeError):
    """The LiteLLM admin API refused a request or could not be reached."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class RunModelAccessError(RuntimeError):
    """The run cannot be issued a model key, so no pod of the run may start."""


class ModelBudgetExceededError(Exception):
    """LiteLLM refused the run's model calls because a run or tenant budget is spent."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"LiteLLM refused the run's model calls with {reason}")
        self.reason = reason


@dataclass(frozen=True)
class TeamLimits:
    max_budget: float = 0.0
    budget_duration: str = ""
    rpm_limit: int = 0
    tpm_limit: int = 0

    def fields(self) -> dict[str, Any]:
        """Every limit field of the team, with None for a limit configured as zero."""
        budget = self.max_budget if self.max_budget > 0 else None
        return {
            "max_budget": budget,
            "budget_duration": (self.budget_duration or None) if budget is not None else None,
            "rpm_limit": self.rpm_limit or None,
            "tpm_limit": self.tpm_limit or None,
        }

    def body(self) -> dict[str, Any]:
        """The team fields to set on creation. A zero limit is omitted."""
        return {name: value for name, value in self.fields().items() if value is not None}

    def changes_from(self, stored: dict[str, Any]) -> dict[str, Any]:
        """The fields /team/update must send to bring a stored team to these limits.

        Only fields whose stored value differs are sent, because LiteLLM recomputes the
        team's budget reset time whenever budget_duration is in the request. A limit now
        configured as zero is sent as null, which LiteLLM applies and so removes the limit.
        """
        return {name: value for name, value in self.fields().items() if stored.get(name) != value}


class LiteLLMAdminClient:
    def __init__(
        self,
        base_url: str,
        master_key: str,
        *,
        timeout: float = _TIMEOUT_SECONDS,
        attempts: int = _ATTEMPTS,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._master_key = master_key
        self._timeout = timeout
        self._attempts = max(1, attempts)
        self._transport = transport
        self._sleep = sleep

    @classmethod
    def from_settings(cls, settings: Any) -> LiteLLMAdminClient:
        from scripts.config import to_host_url

        return cls(to_host_url(settings.litellm_base_url, settings), settings.litellm_master_key)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: Mapping[str, Any] | None = None,
        params: Mapping[str, str] | None = None,
        missing_ok: bool = False,
        secrets: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        payload = await self._send(
            method, path, json=json, params=params, missing_ok=missing_ok, secrets=secrets
        )
        if payload is _MISSING:
            return None
        return payload if isinstance(payload, dict) else {}

    async def _send(
        self,
        method: str,
        path: str,
        *,
        json: Mapping[str, Any] | None = None,
        params: Mapping[str, str] | None = None,
        missing_ok: bool = False,
        secrets: tuple[str, ...] = (),
    ) -> Any:
        from scripts.config import litellm_verify

        headers = {"Authorization": f"Bearer {self._master_key}"}
        async with httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self._timeout,
            transport=self._transport,
            headers=headers,
            verify=litellm_verify(),
        ) as client:
            attempt = 0
            while True:
                attempt += 1
                retrying = attempt < self._attempts
                try:
                    response = await client.request(method, path, json=json, params=params)
                except httpx.TransportError as exc:
                    if retrying:
                        await self._sleep(2.0 ** (attempt - 1))
                        continue
                    raise LiteLLMAdminError(
                        f"LiteLLM at {self.base_url} could not be reached for {method} {path} "
                        f"after {attempt} attempts ({type(exc).__name__})"
                    ) from exc
                if response.status_code in _RETRY_STATUSES and retrying:
                    await self._sleep(_retry_delay(response, attempt))
                    continue
                if response.status_code == httpx.codes.NOT_FOUND and missing_ok:
                    return _MISSING
                if response.is_error:
                    detail = _redact(response.text[:500], (self._master_key, *secrets))
                    raise LiteLLMAdminError(
                        f"LiteLLM answered {response.status_code} to {method} {path} ({detail})",
                        response.status_code,
                    )
                return response.json() if response.content else {}

    async def key_info(self, key: str) -> dict[str, Any] | None:
        """Return the key's record, or None when no live key has this value.

        The key travels in the POST body because the proxy access log records query strings.
        LiteLLM moves a deleted key to a separate table, so it reads as absent here and a run
        that reuses its execution id is issued the key again.
        """
        data = await self._request("POST", "/v2/key/info", json={"keys": [key]}, secrets=(key,))
        records = (data or {}).get("info")
        if not isinstance(records, list) or not records or not isinstance(records[0], dict):
            return None
        return records[0]

    async def generate_key(
        self,
        *,
        key: str,
        alias: str,
        team_id: str,
        max_budget: float | None,
        duration: str | None,
        metadata: Mapping[str, Any],
        allowed_routes: Sequence[str] = (),
        spend: float = 0.0,
    ) -> None:
        body: dict[str, Any] = {
            "key": key,
            "key_alias": alias,
            "team_id": team_id,
            "max_budget": max_budget,
            "duration": duration,
            "metadata": dict(metadata),
        }
        if allowed_routes:
            body["allowed_routes"] = list(allowed_routes)
        if spend:
            body["spend"] = spend
        await self._request("POST", "/key/generate", json=body, secrets=(key,))

    async def update_key(self, *, key: str, duration: str, max_budget: float | None = None) -> None:
        body: dict[str, Any] = {"key": key, "duration": duration}
        if max_budget is not None:
            body["max_budget"] = max_budget
        await self._request("POST", "/key/update", json=body, secrets=(key,))

    async def delete_key(self, key: str) -> bool:
        """Delete the key and return whether it existed."""
        data = await self._request(
            "POST", "/key/delete", json={"keys": [key]}, missing_ok=True, secrets=(key,)
        )
        return data is not None

    async def spend_logs(self, key: str) -> list[dict[str, Any]]:
        """Return the spend log rows of the key, one per model request it made.

        The proxy stores each row under the key's SHA-256 hash, which the request names, so the
        key itself never reaches the proxy access log.
        """
        token = hashlib.sha256(key.encode()).hexdigest()
        rows = await self._send("GET", "/spend/logs", params={"api_key": token})
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    async def key_by_alias(self, alias: str) -> dict[str, Any] | None:
        """Return the record of the key that holds the alias, or None. The record holds the
        key's hash, never its value."""
        data = await self._request(
            "GET", "/key/list", params={"key_alias": alias, "return_full_object": "true"}
        )
        for record in (data or {}).get("keys") or []:
            if isinstance(record, dict) and record.get("key_alias") == alias:
                return record
        return None

    async def delete_key_alias(self, alias: str) -> bool:
        """Delete the key that holds the alias and return whether one existed."""
        data = await self._request(
            "POST", "/key/delete", json={"key_aliases": [alias]}, missing_ok=True
        )
        return data is not None

    async def team_info(self, team_id: str) -> dict[str, Any] | None:
        data = await self._request(
            "GET", "/team/info", params={"team_id": team_id}, missing_ok=True
        )
        if data is None:
            return None
        info = data.get("team_info")
        return info if isinstance(info, dict) else {}

    async def new_team(self, team_id: str, limits: TeamLimits) -> None:
        await self._request(
            "POST",
            "/team/new",
            json={"team_id": team_id, "team_alias": team_id, **limits.body()},
        )

    async def update_team(self, team_id: str, changes: dict[str, Any]) -> None:
        await self._request("POST", "/team/update", json={"team_id": team_id, **changes})

    async def delete_team(self, team_id: str) -> bool:
        """Delete the team and return whether it existed."""
        if await self.team_info(team_id) is None:
            return False
        await self._request("POST", "/team/delete", json={"team_ids": [team_id]}, missing_ok=True)
        return True


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    retry_after = response.headers.get("Retry-After", "")
    return float(retry_after) if retry_after.isdigit() else 2.0 ** (attempt - 1)


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, _REDACTED)
    return text


def derive_run_model_key(secret: str, execution_id: str) -> str:
    """Derive the run's virtual key from a secret and the execution id.

    The value is recomputed wherever it is needed rather than stored or passed between
    activities, so it never enters Temporal history, and any activity of the run can rebuild
    it, including the one that deletes it when the run ends.
    """
    message = f"{_RUN_KEY_CONTEXT}{execution_id}".encode()
    digest = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return f"{_RUN_KEY_PREFIX}{digest}"


def derive_tenant_service_key(secret: str, tenant: str) -> str:
    """Derive the tenant's service key, which makes the model calls that belong to no run."""
    message = f"{_SERVICE_KEY_CONTEXT}{tenant}".encode()
    digest = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return f"{_SERVICE_KEY_PREFIX}{digest}"


def run_key_alias(execution_id: str) -> str:
    return f"run-{execution_id}"


def tenant_service_key_alias(tenant: str) -> str:
    return f"tenant-{tenant}"


def run_key_metadata(tenant: str, execution_id: str) -> dict[str, Any]:
    """The run key's metadata. LiteLLM merges the key's tags into every request the key makes."""
    return {"tenant": tenant, "execution_id": execution_id, "tags": [tenant_tag(tenant)]}


def tenant_team_limits(settings: Any) -> TeamLimits:
    return TeamLimits(
        max_budget=settings.tenant_model_budget_usd,
        budget_duration=settings.tenant_model_budget_duration,
        rpm_limit=settings.tenant_model_rpm_limit,
        tpm_limit=settings.tenant_model_tpm_limit,
    )


async def ensure_team(client: LiteLLMAdminClient, tenant: str, limits: TeamLimits) -> None:
    """Create the tenant's team with the limits unless it exists. A team that exists keeps the
    limits the management plane applied."""
    if await client.team_info(tenant) is not None:
        return
    try:
        await client.new_team(tenant, limits)
    except LiteLLMAdminError as exc:
        if exc.status != httpx.codes.BAD_REQUEST or await client.team_info(tenant) is None:
            raise


async def apply_team_limits(
    client: LiteLLMAdminClient, tenant: str, limits: TeamLimits
) -> dict[str, Any]:
    """Create the tenant's team with the limits, or bring its limits to them, and return the
    fields sent."""
    stored = await client.team_info(tenant)
    if stored is None:
        await ensure_team(client, tenant, limits)
        return limits.body()
    changes = limits.changes_from(stored)
    if changes:
        await client.update_team(tenant, changes)
    return changes


async def _generate_scoped_key(
    client: LiteLLMAdminClient,
    *,
    key: str,
    alias: str,
    tenant: str,
    max_budget: float | None,
    duration: str | None,
    metadata: Mapping[str, Any],
) -> bool:
    """Generate the key on the tenant's team for the model routes only.

    Return False when a concurrent request generated the key first. A key derived another way,
    such as a run key the worker derived from the master key, may hold the alias. That key is
    deleted and the new one starts at its spend, so the budget still counts what the run spent.
    """
    scoped = {
        "key": key,
        "alias": alias,
        "team_id": tenant,
        "max_budget": max_budget,
        "duration": duration,
        "metadata": metadata,
        "allowed_routes": LLM_API_ROUTES,
    }
    try:
        await client.generate_key(**scoped)
        return True
    except LiteLLMAdminError as exc:
        if exc.status != httpx.codes.BAD_REQUEST:
            raise
        if await client.key_info(key) is not None:
            return False
        held = await client.key_by_alias(alias)
        if held is None:
            raise
    await client.delete_key_alias(alias)
    await client.generate_key(**scoped, spend=float(held.get("spend") or 0.0))
    return True


def _require_derivation_secret(secret: str) -> str:
    if not secret:
        raise RunModelAccessError(
            f"{DERIVATION_KEY_SETTING} is empty, so no model key can be derived or issued"
        )
    return secret


async def issue_run_key(
    client: LiteLLMAdminClient,
    *,
    derivation_secret: str,
    tenant: str,
    execution_id: str,
    settings: Any,
    grants: Any = None,
) -> str:
    """Issue or renew the run's key on the tenant's team and return it.

    The caller has checked that the execution belongs to the tenant. ``grants`` is the limit
    grant store whose active grants raise the run budget and the budget of a team this creates.
    """
    key = derive_run_model_key(_require_derivation_secret(derivation_secret), execution_id)
    run_budget, team_budget = await _granted_budgets(settings, tenant, execution_id, grants)
    await ensure_team(client, tenant, replace(tenant_team_limits(settings), max_budget=team_budget))
    duration = f"{settings.run_model_access_ttl_seconds}s"
    if await client.key_info(key) is None and await _generate_scoped_key(
        client,
        key=key,
        alias=run_key_alias(execution_id),
        tenant=tenant,
        max_budget=run_budget,
        duration=duration,
        metadata=run_key_metadata(tenant, execution_id),
    ):
        return key
    await client.update_key(key=key, duration=duration, max_budget=run_budget)
    return key


async def issue_tenant_service_key(
    client: LiteLLMAdminClient, *, derivation_secret: str, tenant: str, settings: Any
) -> str:
    """Issue the tenant's service key, which has no expiry and spends against the team budget."""
    key = derive_tenant_service_key(_require_derivation_secret(derivation_secret), tenant)
    await ensure_team(client, tenant, tenant_team_limits(settings))
    if await client.key_info(key) is None:
        await _generate_scoped_key(
            client,
            key=key,
            alias=tenant_service_key_alias(tenant),
            tenant=tenant,
            max_budget=None,
            duration=None,
            metadata={"tenant": tenant, "tags": [tenant_tag(tenant)]},
        )
    return key


def _require_master_key(settings: Any) -> str:
    master_key = settings.litellm_master_key
    if not master_key:
        raise RunModelAccessError(
            "LITELLM_MASTER_KEY is empty, so no per-run model key can be derived or issued"
        )
    return master_key


async def _granted_budgets(
    settings: Any, tenant: str, execution_id: str, grants: Any
) -> tuple[float, float]:
    run_budget = float(settings.run_model_budget_usd)
    team_budget = float(settings.tenant_model_budget_usd)
    if grants is None:
        return run_budget, team_budget
    from services.orchestration.limit_grants import effective_value

    run_read, team_read = await asyncio.gather(
        effective_value(
            grants, tenant, "RUN_MODEL_BUDGET_USD", run_budget, execution_id=execution_id
        ),
        effective_value(grants, tenant, "TENANT_MODEL_BUDGET_USD", team_budget),
        return_exceptions=True,
    )
    for read in (run_read, team_read):
        if isinstance(read, Exception):
            log.warning("could not read the limit grants of run %s (%s)", execution_id, read)
            return run_budget, team_budget
        if isinstance(read, BaseException):
            raise read
    return cast(float, run_read), cast(float, team_read)


async def revoke_run_model_key(
    execution_id: str,
    *,
    settings: Any = None,
    client: LiteLLMAdminClient | None = None,
) -> bool:
    """Delete the run's virtual key and return whether one existed."""
    from scripts.config import get_settings

    resolved = settings or get_settings()
    key = derive_run_model_key(_require_master_key(resolved), execution_id)
    admin = client or LiteLLMAdminClient.from_settings(resolved)
    return await admin.delete_key(key)


@dataclass(frozen=True)
class KeyUsage:
    spend: float
    llm_calls: int
    tokens: int
    cache_read_tokens: int


async def key_usage(client: LiteLLMAdminClient, key: str) -> KeyUsage:
    """Read what the key spent and the model requests it made from the proxy's records.

    A request the proxy logged as failed counts toward the spend only. The spend is the larger of
    the key's recorded spend and its logged spend, since each is written in its own batch.
    """
    info, rows = await asyncio.gather(client.key_info(key), client.spend_logs(key))
    answered = [row for row in rows if row.get("status") != _FAILED_REQUEST]
    logged_spend = sum(float(row.get("spend") or 0.0) for row in rows)
    return KeyUsage(
        spend=max(float((info or {}).get("spend") or 0.0), logged_spend),
        llm_calls=len(answered),
        tokens=sum(int(row.get("total_tokens") or 0) for row in answered),
        cache_read_tokens=sum(_cache_read_tokens(row) for row in answered),
    )


def _cache_read_tokens(row: Mapping[str, Any]) -> int:
    metadata = row.get("metadata")
    usage = metadata.get("usage_object") if isinstance(metadata, dict) else None
    if not isinstance(usage, dict):
        return 0
    details = usage.get("prompt_tokens_details")
    cached = usage.get("cache_read_input_tokens") or (
        details.get("cached_tokens") if isinstance(details, dict) else 0
    )
    return int(cached or 0)


def classify_budget_refusal(failure_text: str) -> str:
    """Name the budget a LiteLLM refusal message cites, or return an empty string."""
    for prefix, reason in _REFUSAL_REASONS:
        if prefix in failure_text:
            return reason
    return ""
