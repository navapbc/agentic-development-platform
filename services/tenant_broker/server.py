"""HTTP entrypoint of the tenant broker.

The broker holds the LiteLLM master key, MODEL_KEY_DERIVATION_SECRET, and REGISTRY_BOT_TOKEN, the
token of the external registry's read-only bot user, and makes the LiteLLM admin calls and the
registry token requests for the tenants. A caller presents a bearer token, which names a tenant
workload or the management plane. A tenant route takes the tenant from that identity and never
from the request, and ignores a tenant the body names. Every route is a POST with a JSON body.

Tenant routes, for the activity worker, the MCP gateway, and the review worker of an active
tenant:

- /v1/run-keys issues or renews the run key of the body's execution_id. The broker reads the
  execution's tenant from the database and refuses an execution of another tenant, or one the
  database does not record, with 403 execution_not_owned.
- /v1/budget answers the spend and limits of the caller's team, and of the run key of the body's
  execution_id when it names one the caller owns.
- /v1/image-scans answers the scan status of the body's image for the body's arch, without the
  findings the platform's image exceptions accept for the image or for the body's requested
  reference of the same digest.
- /v1/cache-fills pulls the body's pull-through cache image into the cache.
- /v1/run-key-revocations deletes the run key of the body's execution_id, an execution of the
  caller's tenant, and answers whether a key existed.
- /v1/registry-tokens answers a token of the external registry's bot user for the body's
  execution_id, an execution of the caller's tenant, and its lifetime in expires_in_seconds. The
  broker mints it through the Artifactory access token API of the host the platform
  registries.yaml names, with the scope applied-permissions/user, the lifetime
  REGISTRY_ACCESS_TTL_SECONDS sets, 900 seconds by default, and a description naming the tenant
  and the execution. Outside external mode, or without REGISTRY_BOT_TOKEN, it answers 503
  not_configured.

/v1/service-key issues the tenant service key, of the caller's tenant for a tenant caller, and of
the body's tenant for the management plane.

Management routes, for the tenant-admin workload only, which refuse a tenant caller with 403
management_only:

- /v1/team-limits applies the body's limits to the body's tenant's team.
- /v1/key-deletions deletes the run keys of the body's execution_ids, and with service_key the
  tenant service key.
- /v1/team-deletions deletes the body's tenant's team.
- /v1/team-blocks and /v1/team-unblocks block and unblock the body's tenant's team.

/v1/run-budget, for the workflow worker only, answers the run limits of the body's execution_id,
an execution of the body's tenant, with the limit grants applied, and the spend, model requests,
and tokens LiteLLM recorded against its run key. The grants apply on top of the body's configured
limits, the ones the run pinned at its start, or on top of the current settings when the body
names none. The answer carries the base it used as configured.

A missing or refused token answers 401 unauthenticated, and an identity check whose authority did
not answer answers 503 identity_unavailable. A body the route cannot read answers 400
invalid_body. A LiteLLM, AWS, or registry failure answers 502, and a database failure 503.

The service serves the certificate and key that SERVER_TLS_CERTIFICATE_FILE and
SERVER_TLS_KEY_FILE name. No log event carries a key, a token, or the Authorization header.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass
from enum import Enum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, BinaryIO, Protocol, cast

import httpx
import structlog
from botocore.exceptions import BotoCoreError, ClientError
from scripts.config import configured_log_level, get_settings
from sqlalchemy.exc import SQLAlchemyError

from services.http_front_door import REQUEST_TIMEOUT_SECONDS, RequestRejected, read_bounded_body
from services.identity import IdentityRefused, IdentityUnavailable, Principal
from services.integration.litellm_admin import (
    DERIVATION_KEY_SETTING,
    LiteLLMAdminClient,
    LiteLLMAdminError,
    RunModelAccessError,
    TeamLimits,
    apply_team_limits,
    derive_run_model_key,
    derive_tenant_service_key,
    issue_run_key,
    issue_tenant_service_key,
    key_usage,
)
from services.orchestration.task_queues import TENANT_NAME
from services.tenant_broker import (
    BUDGET_PATH,
    CACHE_FILLS_PATH,
    IMAGE_SCANS_PATH,
    KEY_DELETIONS_PATH,
    MANAGEMENT_WORKLOAD,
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
from services.tenant_broker.auth import CallerIdentity, PlatformVerifier
from services.tenant_broker.images import (
    ARCHITECTURES,
    ImageRefused,
    TenantImages,
    load_platform_exceptions,
)
from services.tenant_broker.registry_tokens import (
    RegistryTokenError,
    RegistryTokens,
    RegistryTokensNotConfigured,
)
from services.tenant_broker.team_blocks import TEAM_BLOCKS_PATH, TEAM_UNBLOCKS_PATH, team_block

log = structlog.get_logger("tenant-broker")

SERVICE = "tenant-broker"
ROUTE_SECONDS = 25.0
EXECUTION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
MAX_EXECUTION_IDS = 1000
WEB_IDENTITY_ISSUER_SETTING = "WEB_IDENTITY_ISSUER"
TENANT_ADMIN_ROLES_SETTING = "TENANT_ADMIN_ROLE_ARNS"
WORKFLOW_WORKER_ROLES_SETTING = "WORKFLOW_WORKER_ROLE_ARNS"
RUN_LIMIT_SETTINGS = {
    "max_cost_usd": ("IMPLEMENTATION_MAX_COST_USD", "implementation_max_cost_usd"),
    "max_llm_calls": ("IMPLEMENTATION_MAX_LLM_CALLS", "implementation_max_llm_calls"),
    "max_tokens": ("IMPLEMENTATION_MAX_TOKENS", "implementation_max_tokens"),
}


class Access(Enum):
    TENANT = "tenant"
    MANAGEMENT = "management"
    TENANT_OR_MANAGEMENT = "tenant or management"
    WORKFLOW = "workflow"


@dataclass(frozen=True)
class Reply:
    status: int
    body: Mapping[str, Any]


class _Refused(Exception):
    def __init__(self, status: int, error: str, reason: str) -> None:
        super().__init__(reason)
        self.reply = Reply(status, {"error": error, "reason": reason})


class Identity(Protocol):
    def principal(self, token: str) -> Principal: ...


class ExecutionTenants(Protocol):
    async def tenant_of(self, execution_id: str) -> str | None: ...


class PostgresExecutionTenants:
    """Read an execution's tenant with the broker's platform database credentials."""

    async def tenant_of(self, execution_id: str) -> str | None:
        from database.engine import shared_platform_engine
        from database.models.schema import executions
        from sqlalchemy import select

        query = select(executions.c.tenant).where(executions.c.execution_id == execution_id)
        async with shared_platform_engine().connect() as conn:
            return (await conn.execute(query)).scalar_one_or_none()


Action = Callable[[Principal, Mapping[str, Any]], Awaitable[Mapping[str, Any]]]


class BrokerService:
    def __init__(
        self,
        *,
        identity: Identity,
        admin: LiteLLMAdminClient,
        derivation_secret: str,
        executions: ExecutionTenants,
        settings: Any,
        images: TenantImages,
        grants: Any = None,
        registry_tokens: Callable[[], RegistryTokens] | None = None,
    ) -> None:
        self._identity = identity
        self._admin = admin
        self._derivation_secret = derivation_secret
        self._executions = executions
        self._settings = settings
        self._images = images
        self._grants = grants
        self._registry_tokens = registry_tokens
        self._routes: dict[str, tuple[Access, Action]] = {
            RUN_KEYS_PATH: (Access.TENANT, self._run_key),
            SERVICE_KEY_PATH: (Access.TENANT_OR_MANAGEMENT, self._service_key),
            BUDGET_PATH: (Access.TENANT, self._budget),
            IMAGE_SCANS_PATH: (Access.TENANT, self._image_scan),
            CACHE_FILLS_PATH: (Access.TENANT, self._cache_fill),
            RUN_KEY_REVOCATIONS_PATH: (Access.TENANT, self._run_key_revocation),
            REGISTRY_TOKENS_PATH: (Access.TENANT, self._registry_token),
            RUN_BUDGET_PATH: (Access.WORKFLOW, self._run_budget),
            TEAM_LIMITS_PATH: (Access.MANAGEMENT, self._team_limits),
            KEY_DELETIONS_PATH: (Access.MANAGEMENT, self._key_deletions),
            TEAM_DELETIONS_PATH: (Access.MANAGEMENT, self._team_deletions),
            TEAM_BLOCKS_PATH: (Access.MANAGEMENT, team_block(self._admin, _tenant, blocked=True)),
            TEAM_UNBLOCKS_PATH: (
                Access.MANAGEMENT,
                team_block(self._admin, _tenant, blocked=False),
            ),
        }

    def serves(self, path: str) -> bool:
        return path in self._routes

    async def handle(self, path: str, authorization: str | None, body: bytes) -> Reply:
        route = self._routes.get(path)
        if route is None:
            return Reply(404, {"error": "not_found", "reason": f"no route {path}"})
        access, action = route
        try:
            principal = await self._principal(authorization)
            _admit(access, principal)
            return Reply(200, await action(principal, _payload(body)))
        except _Refused as exc:
            return exc.reply
        except ImageRefused as exc:
            return Reply(exc.status, {"error": exc.error, "reason": exc.reason})
        except RunModelAccessError as exc:
            log.error("tenant_broker_not_configured", path=path, reason=str(exc))
            return _failure(503, "not_configured", "the broker cannot derive model keys")
        except LiteLLMAdminError as exc:
            log.error("tenant_broker_litellm_failed", path=path, status=exc.status)
            return _failure(502, "litellm_unavailable", "LiteLLM did not serve the request")
        except (ClientError, BotoCoreError) as exc:
            log.error("tenant_broker_aws_failed", path=path, reason=type(exc).__name__)
            return _failure(502, "aws_unavailable", "AWS did not serve the request")
        except (httpx.HTTPError, RegistryTokenError) as exc:
            log.error("tenant_broker_registry_failed", path=path, reason=type(exc).__name__)
            return _failure(502, "registry_unavailable", "the registry did not serve the request")
        except (SQLAlchemyError, OSError) as exc:
            log.error("tenant_broker_database_failed", path=path, reason=type(exc).__name__)
            return _failure(503, "database_unavailable", "the database did not answer")

    async def _principal(self, authorization: str | None) -> Principal:
        scheme, _, token = (authorization or "").partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            raise _Refused(401, "unauthenticated", "a bearer token is required")
        try:
            return await asyncio.to_thread(self._identity.principal, token)
        except IdentityRefused as exc:
            raise _Refused(401, "unauthenticated", exc.reason) from exc
        except IdentityUnavailable as exc:
            raise _Refused(503, "identity_unavailable", str(exc)) from exc

    async def _owned_execution(self, principal: Principal, payload: Mapping[str, Any]) -> str:
        return await self._execution_of(cast(str, principal.tenant), payload)

    async def _execution_of(self, tenant: str, payload: Mapping[str, Any]) -> str:
        execution_id = _string(payload, "execution_id")
        if not EXECUTION_ID.fullmatch(execution_id):
            raise _Refused(400, "invalid_body", "execution_id is not an execution id")
        if await self._executions.tenant_of(execution_id) != tenant:
            raise _Refused(
                403, "execution_not_owned", f"the execution does not belong to tenant {tenant}"
            )
        return execution_id

    async def _run_key(self, principal: Principal, payload: Mapping[str, Any]) -> dict[str, Any]:
        tenant = cast(str, principal.tenant)
        execution_id = await self._owned_execution(principal, payload)
        key = await issue_run_key(
            self._admin,
            derivation_secret=self._derivation_secret,
            tenant=tenant,
            execution_id=execution_id,
            settings=self._settings,
            grants=self._grants,
        )
        log.info("tenant_broker_run_key_issued", tenant=tenant, execution_id=execution_id)
        return {
            "key": key,
            "team_id": tenant,
            "expires_in_seconds": self._settings.run_model_access_ttl_seconds,
        }

    async def _service_key(
        self, principal: Principal, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        tenant = principal.tenant or _tenant(payload)
        key = await issue_tenant_service_key(
            self._admin,
            derivation_secret=self._derivation_secret,
            tenant=tenant,
            settings=self._settings,
        )
        log.info("tenant_broker_service_key_issued", tenant=tenant, caller=principal.workload)
        return {"key": key, "team_id": tenant}

    async def _budget(self, principal: Principal, payload: Mapping[str, Any]) -> dict[str, Any]:
        tenant = cast(str, principal.tenant)
        team = await self._admin.team_info(tenant) or {}
        answer: dict[str, Any] = {
            "team_id": tenant,
            "team": {
                name: team.get(name)
                for name in ("spend", "max_budget", "budget_duration", "budget_reset_at")
            },
        }
        if payload.get("execution_id"):
            execution_id = await self._owned_execution(principal, payload)
            key = derive_run_model_key(self._derivation_secret, execution_id)
            run = await self._admin.key_info(key)
            answer["run"] = (
                {"spend": run.get("spend"), "max_budget": run.get("max_budget")} if run else None
            )
        return answer

    async def _run_key_revocation(
        self, principal: Principal, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        execution_id = await self._owned_execution(principal, payload)
        key = derive_run_model_key(self._derivation_secret, execution_id)
        deleted = await self._admin.delete_key(key)
        log.info(
            "tenant_broker_run_key_revoked",
            tenant=principal.tenant,
            execution_id=execution_id,
            deleted=deleted,
        )
        return {"deleted": deleted}

    async def _registry_token(
        self, principal: Principal, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        tenant = cast(str, principal.tenant)
        execution_id = await self._owned_execution(principal, payload)
        try:
            if self._registry_tokens is None:
                raise RegistryTokensNotConfigured("the broker has no registry token issuer")
            tokens = self._registry_tokens()
        except RegistryTokensNotConfigured as exc:
            log.error("tenant_broker_registry_not_configured", reason=str(exc))
            raise _Refused(503, "not_configured", str(exc)) from None
        issued = await asyncio.to_thread(tokens.issue, tenant, execution_id)
        log.info(
            "tenant_broker_registry_token_issued",
            tenant=tenant,
            execution_id=execution_id,
            expires_in_seconds=issued.expires_in_seconds,
        )
        return {"token": issued.token, "expires_in_seconds": issued.expires_in_seconds}

    async def _run_budget(self, principal: Principal, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Answer a run's limits with its grants applied, on top of the base the run pinned at
        its start when the body names one, and otherwise on top of the current settings."""
        tenant = _tenant(payload)
        execution_id = await self._execution_of(tenant, payload)
        configured = _run_limit_base(payload) or {
            field: float(getattr(self._settings, setting))
            for field, (_, setting) in RUN_LIMIT_SETTINGS.items()
        }
        limits = {
            field: await self._run_limit(tenant, execution_id, limit, configured[field])
            for field, (limit, _) in RUN_LIMIT_SETTINGS.items()
        }
        key = derive_run_model_key(self._derivation_secret, execution_id)
        usage = await key_usage(self._admin, key)
        return {
            "configured": configured,
            "limits": limits,
            "usage": {
                "cost_usd": usage.spend,
                "llm_calls": usage.llm_calls,
                "tokens": usage.tokens,
                "cache_read_tokens": usage.cache_read_tokens,
            },
        }

    async def _run_limit(
        self, tenant: str, execution_id: str, limit: str, configured: float
    ) -> float:
        if self._grants is None:
            return configured
        from services.orchestration.limit_grants import effective_value

        return await effective_value(
            self._grants, tenant, limit, configured, execution_id=execution_id
        )

    async def _image_scan(self, principal: Principal, payload: Mapping[str, Any]) -> dict[str, Any]:
        reference = _string(payload, "image")
        arch = _string(payload, "arch")
        if arch not in ARCHITECTURES:
            raise _Refused(400, "invalid_body", f"arch must be one of {sorted(ARCHITECTURES)}")
        requested = str(payload.get("requested") or "")
        status = await asyncio.to_thread(
            self._images.scan, cast(str, principal.tenant), reference, arch, requested
        )
        return status.body()

    async def _cache_fill(self, principal: Principal, payload: Mapping[str, Any]) -> dict[str, Any]:
        reference = _string(payload, "image")
        await asyncio.to_thread(self._images.fill, cast(str, principal.tenant), reference)
        log.info("tenant_broker_cache_filled", tenant=principal.tenant, image=reference)
        return {"filled": True}

    async def _team_limits(
        self, principal: Principal, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        tenant = _tenant(payload)
        try:
            limits = TeamLimits(
                max_budget=float(payload.get("max_budget") or 0.0),
                budget_duration=str(payload.get("budget_duration") or ""),
                rpm_limit=int(payload.get("rpm_limit") or 0),
                tpm_limit=int(payload.get("tpm_limit") or 0),
            )
        except TypeError, ValueError:
            raise _Refused(400, "invalid_body", "a limit is not a number") from None
        if min(limits.max_budget, limits.rpm_limit, limits.tpm_limit) < 0:
            raise _Refused(400, "invalid_body", "a limit is negative")
        applied = await apply_team_limits(self._admin, tenant, limits)
        log.info("tenant_broker_team_limits_applied", tenant=tenant, applied=sorted(applied))
        return {"team_id": tenant, "applied": applied}

    async def _key_deletions(
        self, principal: Principal, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        tenant = _tenant(payload)
        execution_ids = payload.get("execution_ids") or []
        if (
            not isinstance(execution_ids, list)
            or len(execution_ids) > MAX_EXECUTION_IDS
            or not all(
                isinstance(item, str) and EXECUTION_ID.fullmatch(item) for item in execution_ids
            )
        ):
            raise _Refused(400, "invalid_body", "execution_ids is not a list of execution ids")
        keys = [derive_run_model_key(self._derivation_secret, item) for item in execution_ids]
        if payload.get("service_key") is True:
            keys.append(derive_tenant_service_key(self._derivation_secret, tenant))
        deleted = 0
        for key in keys:
            deleted += await self._admin.delete_key(key)
        log.info("tenant_broker_keys_deleted", tenant=tenant, deleted=deleted)
        return {"team_id": tenant, "deleted": deleted}

    async def _team_deletions(
        self, principal: Principal, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        tenant = _tenant(payload)
        deleted = await self._admin.delete_team(tenant)
        log.info("tenant_broker_team_deleted", tenant=tenant, deleted=deleted)
        return {"team_id": tenant, "deleted": deleted}


def _admit(access: Access, principal: Principal) -> None:
    management = principal.tenant is None and principal.workload == MANAGEMENT_WORKLOAD
    if access is Access.WORKFLOW:
        if principal.tenant is not None or principal.workload != WORKFLOW_WORKLOAD:
            raise _Refused(403, "workflow_only", "only the workflow worker calls this route")
        return
    if access is Access.TENANT and principal.tenant is None:
        raise _Refused(403, "tenant_only", "only a tenant workload calls this route")
    if access is Access.MANAGEMENT and not management:
        raise _Refused(403, "management_only", "only the management plane calls this route")
    if access is Access.TENANT_OR_MANAGEMENT and principal.tenant is None and not management:
        raise _Refused(403, "management_only", "only the management plane names a tenant")


def _payload(body: bytes) -> Mapping[str, Any]:
    if not body:
        return {}
    try:
        payload = json.loads(body)
    except ValueError:
        raise _Refused(400, "invalid_body", "the body is not JSON") from None
    if not isinstance(payload, dict):
        raise _Refused(400, "invalid_body", "the body is not a JSON object")
    return payload


def _string(payload: Mapping[str, Any], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value:
        raise _Refused(400, "invalid_body", f"the body has no {name}")
    return value


def _run_limit_base(payload: Mapping[str, Any]) -> dict[str, float] | None:
    base = payload.get("configured")
    if base is None:
        return None
    if not isinstance(base, Mapping):
        raise _Refused(400, "invalid_body", "configured is not a set of run limits")
    values: dict[str, float] = {}
    for field in RUN_LIMIT_SETTINGS:
        value = base.get(field)
        if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
            raise _Refused(400, "invalid_body", f"configured has no {field} of zero or more")
        values[field] = float(value)
    return values


def _tenant(payload: Mapping[str, Any]) -> str:
    tenant = _string(payload, "tenant")
    if not TENANT_NAME.fullmatch(tenant):
        raise _Refused(400, "invalid_body", "tenant is not a tenant name")
    return tenant


def _failure(status: int, error: str, reason: str) -> Reply:
    return Reply(status, {"error": error, "reason": reason})


Submit = Callable[[Coroutine[Any, Any, Reply]], Reply]


def build_handler(service: BrokerService, submit: Submit) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        timeout = REQUEST_TIMEOUT_SECONDS

        def do_GET(self) -> None:
            if self.path in ("/health", "/healthz", "/ready", "/"):
                self._respond(Reply(200, {"status": "ok", "service": SERVICE}))
            else:
                self._respond(Reply(404, {"error": "not_found", "reason": "no route"}))

        def do_POST(self) -> None:
            if not service.serves(self.path):
                self._respond(Reply(404, {"error": "not_found", "reason": "no route"}))
                return
            try:
                body = read_bounded_body(
                    cast(BinaryIO, self.rfile), cast(Mapping[str, str], self.headers)
                )
            except RequestRejected as exc:
                self.close_connection = True
                self._respond(Reply(exc.status, {"error": "invalid_body", "reason": exc.message}))
                return
            self._respond(
                submit(service.handle(self.path, self.headers.get("Authorization"), body))
            )

        def _respond(self, reply: Reply) -> None:
            encoded = json.dumps(reply.body).encode()
            self.send_response(reply.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: object) -> None:
            return

    return Handler


def _platform_verifiers() -> dict[str, PlatformVerifier]:
    """The verifiers of the management plane's and the workflow worker's tokens that the broker's
    settings configure."""
    from services.identity.aws_web_identity import AwsWebIdentityVerifier
    from services.identity.local_issuer import (
        ISSUER_KEY_SETTING,
        LOCAL_ISSUER,
        LocalIssuerVerifier,
    )

    verifiers: dict[str, PlatformVerifier] = {}
    if key := os.environ.get(ISSUER_KEY_SETTING, "").strip():
        verifiers[LOCAL_ISSUER] = LocalIssuerVerifier(
            key, SERVICE_ACCOUNT_AUDIENCE, {MANAGEMENT_WORKLOAD, WORKFLOW_WORKLOAD}
        )
    issuer = os.environ.get(WEB_IDENTITY_ISSUER_SETTING, "").strip()
    roles = {
        arn: workload
        for setting, workload in (
            (TENANT_ADMIN_ROLES_SETTING, MANAGEMENT_WORKLOAD),
            (WORKFLOW_WORKER_ROLES_SETTING, WORKFLOW_WORKLOAD),
        )
        for arn in (item.strip() for item in os.environ.get(setting, "").split(","))
        if arn
    }
    if issuer and roles:
        verifiers[issuer.rstrip("/")] = AwsWebIdentityVerifier(
            issuer, SERVICE_ACCOUNT_AUDIENCE, roles
        )
    return verifiers


def _aws_clients() -> Callable[[str], Mapping[str, Any]]:
    import boto3

    lock = threading.Lock()
    clients: dict[str, Mapping[str, Any]] = {}

    def for_region(region: str) -> Mapping[str, Any]:
        with lock:
            if region not in clients:
                clients[region] = {
                    "ecr": boto3.client("ecr", region_name=region),
                    "inspector2": boto3.client("inspector2", region_name=region),
                }
            return clients[region]

    return for_region


def main() -> None:
    from services.identity.kubernetes import KubernetesTokenReview, in_cluster_client
    from services.integration.image_policy import load_policy
    from services.integration.registry_tenants import ACTIVE, RegistryTenants
    from services.orchestration.gates.registry_auth import ecr_token
    from services.orchestration.limit_grants import PostgresLimitGrants
    from services.repository_intelligence.tenants import served_tenants
    from services.server_tls import wrap
    from services.tenant_broker import registry_tokens

    logging.basicConfig(level=configured_log_level())
    settings = get_settings()
    derivation_secret = os.environ.get(DERIVATION_KEY_SETTING, "").strip()
    if not derivation_secret or not settings.litellm_master_key:
        raise SystemExit(f"the tenant broker needs LITELLM_MASTER_KEY and {DERIVATION_KEY_SETTING}")
    certificate, key = settings.server_tls_certificate_file, settings.server_tls_key_file
    if not (settings.server_tls and certificate and key):
        raise SystemExit(
            "the tenant broker serves only a certificate its callers verify. Set SERVER_TLS, "
            "SERVER_TLS_CERTIFICATE_FILE, and SERVER_TLS_KEY_FILE"
        )
    tenants = RegistryTenants(settings, served_tenants(settings))
    registry_client = httpx.Client(timeout=registry_tokens.REQUEST_TIMEOUT_SECONDS)
    identity = CallerIdentity(
        review=KubernetesTokenReview(in_cluster_client(), SERVICE_ACCOUNT_AUDIENCE),
        tenants=lambda: tenants.tenants(ACTIVE),
        platform=_platform_verifiers(),
    )
    service = BrokerService(
        identity=identity,
        admin=LiteLLMAdminClient.from_settings(settings),
        derivation_secret=derivation_secret,
        executions=PostgresExecutionTenants(),
        settings=settings,
        images=TenantImages(
            policy=load_policy,
            platform_exceptions=load_platform_exceptions,
            clients=_aws_clients(),
            registry_token=ecr_token,
            registry=httpx.Client(),
        ),
        grants=PostgresLimitGrants(),
        registry_tokens=lambda: registry_tokens.load_registry_tokens(registry_client),
    )
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, name="tenant-broker-loop", daemon=True).start()

    def submit(call: Coroutine[Any, Any, Reply]) -> Reply:
        future = asyncio.run_coroutine_threadsafe(call, loop)
        try:
            return future.result(ROUTE_SECONDS)
        except TimeoutError:
            future.cancel()
            return _failure(504, "deadline_exceeded", "the request did not finish in time")

    server = ThreadingHTTPServer((settings.bind_host, PORT), build_handler(service, submit))
    wrap(server, enabled=True, certificate_file=certificate, key_file=key)
    log.info("tenant_broker_listening", url=f"https://{settings.bind_host}:{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
