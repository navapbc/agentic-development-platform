"""Coordination-service entrypoint: health plus idempotency, sequencing, and claim RPC.

Every POST carries the bearer token of a tenant's activity worker or MCP gateway. The service
takes the tenant from that token's verified identity and ignores any tenant the body names, so
each caller reserves, records, sequences, claims, and reads only its own tenant's records. A
missing or refused token answers 401, and an identity check whose authority did not answer
answers 503.

The service serves the certificate and key that SERVER_TLS_CERTIFICATE_FILE and
SERVER_TLS_KEY_FILE name.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import asdict, fields
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, BinaryIO, cast

from database.engine import create_platform_engine
from scripts.config import configured_log_level, get_settings
from sqlalchemy import text

from services.coordination import PORT
from services.coordination.auth import SERVICE_ACCOUNT_AUDIENCE, CallerIdentity
from services.coordination.claims import (
    PostgresWorkClaimStore,
    WorkClaimStore,
    WorkUnit,
    partition_by_file_impact,
)
from services.coordination.idempotency import (
    PostgresSideEffectLedger,
    SideEffectLedger,
    SideEffectRef,
)
from services.coordination.sequencing import (
    PostgresSequenceGate,
    SequencedAction,
    SequenceGate,
)
from services.http_front_door import (
    REQUEST_TIMEOUT_SECONDS,
    RequestRejected,
    read_bounded_body,
)
from services.identity import IdentityRefused, IdentityUnavailable
from services.orchestration.task_queues import tenant_namespace

logging.basicConfig(level=configured_log_level())
log = logging.getLogger("coordination-service")


async def _ping(database_url: str) -> None:
    engine = create_platform_engine(database_url)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    finally:
        await engine.dispose()


def _agent_platform_healthy(loop: asyncio.AbstractEventLoop) -> bool:
    try:
        asyncio.run_coroutine_threadsafe(_ping(get_settings().database_url), loop).result()
        return True
    except Exception:
        log.exception("agent_platform ping failed")
        return False


def build_handler(
    ledger: SideEffectLedger,
    gate: SequenceGate,
    claim_store: WorkClaimStore,
    loop: asyncio.AbstractEventLoop,
    *,
    identity: CallerIdentity,
) -> type[BaseHTTPRequestHandler]:
    def _run(coro: Coroutine[Any, Any, Any]) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, loop).result()

    class Handler(BaseHTTPRequestHandler):
        timeout = REQUEST_TIMEOUT_SECONDS

        def do_GET(self) -> None:
            if self.path in ("/health", "/healthz", "/"):
                healthy = _agent_platform_healthy(loop)
                self._respond(
                    200 if healthy else 503,
                    {"status": "ok" if healthy else "degraded", "service": "coordination"},
                )
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self) -> None:
            try:
                tenant = self._tenant()
            except IdentityRefused:
                self.close_connection = True
                self._respond(401, {"error": "unauthorized"})
                return
            except IdentityUnavailable:
                log.exception("the caller's identity could not be verified")
                self.close_connection = True
                self._respond(503, {"error": "identity unavailable"})
                return
            try:
                payload = self._read_json()
            except RequestRejected as exc:
                self.close_connection = True
                self._respond(exc.status, {"error": exc.message})
                return
            except ValueError:
                self._respond(400, {"error": "invalid json body"})
                return
            try:
                result = self._dispatch(self.path, payload, tenant)
            except KeyError:
                self.send_response(404)
                self.end_headers()
                return
            except (TypeError, ValueError) as exc:
                self._respond(400, {"error": str(exc)})
                return
            self._respond(200, result)

        def _tenant(self) -> str:
            scheme, _, token = (self.headers.get("Authorization") or "").partition(" ")
            token = token.strip()
            if scheme.lower() != "bearer" or not token:
                raise IdentityRefused("a bearer token is required")
            return identity.tenant(token)

        def _dispatch(self, path: str, payload: dict[str, Any], tenant: str) -> dict[str, Any]:
            payload = {**payload, "tenant": tenant}
            if path == "/idempotency/reserve":
                ref = SideEffectRef(**payload)
                return asdict(_run(ledger.reserve(ref)))
            if path == "/idempotency/record":
                result = payload.pop("result")
                ref = SideEffectRef(**payload)
                return asdict(_run(ledger.record(ref, result)))
            if path == "/sequence/admit":
                action = SequencedAction(**payload)
                return asdict(_run(gate.admit(action)))
            if path == "/claims/try":
                unit = _work_unit(payload)
                return asdict(_run(claim_store.try_claim(unit)))
            if path == "/claims/covering":
                claims = _run(
                    claim_store.active_claims_covering(
                        payload["path"],
                        task_id=payload["task_id"],
                        work_unit=payload["work_unit"],
                        tenant=tenant,
                        repo=payload.get("repo", ""),
                    )
                )
                return {"claims": [asdict(claim) for claim in claims]}
            if path == "/claims/next_batch":
                units = [_work_unit({**u, "tenant": tenant}) for u in payload["units"]]
                schedule = partition_by_file_impact(units)
                return {
                    "admitted": [asdict(u) for u in schedule.admitted],
                    "deferred": [asdict(u) for u in schedule.deferred],
                }
            raise KeyError(path)

        def _read_json(self) -> dict[str, Any]:
            raw = read_bounded_body(
                cast(BinaryIO, self.rfile), cast(Mapping[str, str], self.headers)
            )
            try:
                return json.loads(raw or b"{}")
            except json.JSONDecodeError as exc:
                raise ValueError(str(exc)) from exc

        def _respond(self, code: int, body: dict[str, Any]) -> None:
            encoded = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: Any) -> None:
            return

    return Handler


_WORK_UNIT_FIELDS = frozenset(field.name for field in fields(WorkUnit))


def _work_unit(payload: dict[str, Any]) -> WorkUnit:
    """Read a work unit, ignoring the fields a newer worker sends that this build does not know.

    Workers and the coordination service roll out separately, so a worker of a newer build can
    reach this service first.
    """
    unknown = sorted(set(payload) - _WORK_UNIT_FIELDS)
    if unknown:
        log.warning("ignoring work unit fields this build does not know: %s", ", ".join(unknown))
    data = {key: value for key, value in payload.items() if key in _WORK_UNIT_FIELDS}
    data["file_impact"] = tuple(data.get("file_impact") or ())
    return WorkUnit(**data)


def _temporal_owner_active() -> Callable[[str, str], Awaitable[bool]]:
    """Answer whether a claim's owner workflow runs, asked in its tenant's Temporal namespace."""
    settings = get_settings()
    clients: dict[str, Any] = {}
    lock = asyncio.Lock()

    async def _client(namespace: str) -> Any:
        from services import temporal_client

        async with lock:
            if namespace not in clients:
                clients[namespace] = await temporal_client.connect(
                    settings.temporal_host, settings, namespace=namespace
                )
            return clients[namespace]

    async def _active(tenant: str, workflow_id: str) -> bool:
        from temporalio.client import WorkflowExecutionStatus
        from temporalio.service import RPCError, RPCStatusCode

        namespace = tenant_namespace(tenant)
        try:
            client = await _client(namespace)
            description = await client.get_workflow_handle(workflow_id).describe()
        except RPCError as exc:
            return exc.status != RPCStatusCode.NOT_FOUND
        except Exception:  # noqa: BLE001
            clients.pop(namespace, None)
            return True
        return description.status == WorkflowExecutionStatus.RUNNING

    return _active


def main() -> None:
    from database.schema_guard import wait_for_platform_schema

    from services.identity.kubernetes import KubernetesTokenReview, in_cluster_client
    from services.integration.registry_tenants import ACTIVE, RegistryTenants
    from services.repository_intelligence.tenants import served_tenants
    from services.server_tls import wrap

    settings = get_settings()
    certificate, key = settings.server_tls_certificate_file, settings.server_tls_key_file
    if not (settings.server_tls and certificate and key):
        raise SystemExit(
            "the coordination service serves only a certificate its callers verify. Set "
            "SERVER_TLS, SERVER_TLS_CERTIFICATE_FILE, and SERVER_TLS_KEY_FILE"
        )
    asyncio.run(wait_for_platform_schema(settings.database_url))
    tenants = RegistryTenants(settings, served_tenants(settings))
    identity = CallerIdentity(
        review=KubernetesTokenReview(in_cluster_client(), SERVICE_ACCOUNT_AUDIENCE),
        tenants=lambda: tenants.tenants(ACTIVE),
    )
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, name="coordination-loop", daemon=True).start()
    handler = build_handler(
        PostgresSideEffectLedger(),
        PostgresSequenceGate(),
        PostgresWorkClaimStore(owner_active=_temporal_owner_active()),
        loop,
        identity=identity,
    )
    server = ThreadingHTTPServer((settings.bind_host, PORT), handler)
    wrap(server, enabled=True, certificate_file=certificate, key_file=key)
    log.info("coordination-service listening on https://%s:%d", settings.bind_host, PORT)
    server.serve_forever()


if __name__ == "__main__":
    main()
