"""The one path every platform client takes to connect to Temporal.

TLS is on when `TEMPORAL_TLS_CA` or `TEMPORAL_TLS_SERVER_NAME` is set and off when both are
empty, which is the local stack. `TEMPORAL_TLS_CA` holds the PEM bundle that issued the
frontend certificate, either inline, as ECS injects it from Secrets Manager, or as a file path.
With only a server name, the system trust store verifies the frontend, as for a public ACM
certificate. The server name is the name the frontend certificate carries, which differs from
the NLB address the client dials.

A process connects to its tenant's namespace, tenant-<tenant>, or to the platform namespace without
a tenant, unless it names the namespace. It presents a bearer token for the Temporal audience,
which the server's claim mapper verifies, and replaces the token every TOKEN_REFRESH_SECONDS so a
long-lived client never presents an expired one. The token comes from the first of these the
process environment or its settings files set:

- TEMPORAL_TOKEN_FILE names a pod's projected service account token, which the kubelet rotates in
  place, so the file is read again on every refresh.
- TEMPORAL_WEB_IDENTITY_AUDIENCE names the audience of the AWS outbound web identity token an ECS
  task or Lambda function of the platform requests from STS.
- LOCAL_IDENTITY_ISSUER_KEY signs a local issuer token for a Compose service or workstation command
  of the local stack.

A process with none of them presents no token, and the server admits it only to its health checks.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
import weakref
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NoReturn, Protocol

from scripts.config import Settings, settings_files
from temporalio.client import Client
from temporalio.service import TLSConfig

from services.orchestration.task_queues import process_namespace, tenant_namespace

log = logging.getLogger(__name__)

_PEM_PREFIX = "-----BEGIN"
TEMPORAL_AUDIENCE = "temporal"
CREDENTIAL_FILE_SETTING = "TEMPORAL_TOKEN_FILE"
WEB_IDENTITY_AUDIENCE_SETTING = "TEMPORAL_WEB_IDENTITY_AUDIENCE"
LOCAL_ISSUER_KEY_SETTING = "LOCAL_IDENTITY_ISSUER_KEY"
LOCAL_WORKLOAD = "local-platform"
TOKEN_REFRESH_SECONDS = 60.0
WEB_IDENTITY_LIFETIME_SECONDS = 900
# A minted token is replaced once this share of its lifetime has passed, well before it expires.
_RENEW_SHARE = 0.5

_refreshes: set[asyncio.Task[None]] = set()


def tls_config(settings: Settings) -> TLSConfig | bool:
    ca = settings.temporal_tls_ca.strip()
    server_name = settings.temporal_tls_server_name.strip()
    if not ca and not server_name:
        return False
    return TLSConfig(server_root_ca_cert=_ca_bundle(ca) if ca else None, domain=server_name or None)


def _ca_bundle(value: str) -> bytes:
    if value.startswith(_PEM_PREFIX):
        return value.encode()
    path = Path(value).expanduser()
    if not path.is_file():
        raise ValueError(
            f"TEMPORAL_TLS_CA names {path}, which is not a file. Set it to the PEM bundle or to "
            "the path of a file holding it."
        )
    return path.read_bytes()


class TokenSource(Protocol):
    def token(self) -> str: ...


class ProjectedToken:
    def __init__(self, path: str) -> None:
        self._path = Path(path)

    def token(self) -> str:
        return self._path.read_text(encoding="utf-8").strip()


class _MintedToken:
    def __init__(self, lifetime_seconds: float, clock: Callable[[], float] = time.time) -> None:
        self._lifetime = lifetime_seconds
        self._clock = clock
        self._current = ""
        self._minted_at = 0.0

    def token(self) -> str:
        now = self._clock()
        if not self._current or now - self._minted_at >= self._lifetime * _RENEW_SHARE:
            self._current = self._mint()
            self._minted_at = now
        return self._current

    def _mint(self) -> str:
        raise NotImplementedError


class LocalIssuerToken(_MintedToken):
    def __init__(self, key: str) -> None:
        from services.identity.local_issuer import TOKEN_LIFETIME_SECONDS, LocalIssuer

        super().__init__(TOKEN_LIFETIME_SECONDS)
        self._issuer = LocalIssuer(key)

    def _mint(self) -> str:
        return self._issuer.token(LOCAL_WORKLOAD, TEMPORAL_AUDIENCE)


class WebIdentityToken(_MintedToken):
    def __init__(self, audience: str) -> None:
        super().__init__(WEB_IDENTITY_LIFETIME_SECONDS)
        self._audience = audience

    def _mint(self) -> str:
        import boto3

        response = boto3.client("sts").get_web_identity_token(
            Audience=[self._audience],
            SigningAlgorithm="RS256",
            DurationSeconds=WEB_IDENTITY_LIFETIME_SECONDS,
        )
        return response["WebIdentityToken"]


def token_source(values: Mapping[str, str | None]) -> TokenSource | None:
    """Return the token source the settings name, or None when they name none."""
    if path := (values.get(CREDENTIAL_FILE_SETTING) or "").strip():
        return ProjectedToken(path)
    if audience := (values.get(WEB_IDENTITY_AUDIENCE_SETTING) or "").strip():
        return WebIdentityToken(audience)
    if key := (values.get(LOCAL_ISSUER_KEY_SETTING) or "").strip():
        return LocalIssuerToken(key)
    return None


def process_values() -> dict[str, str | None]:
    from dotenv import dotenv_values

    values: dict[str, str | None] = {}
    for path in settings_files():
        values.update({key.upper(): value for key, value in dotenv_values(path).items()})
    values.update({key.upper(): value for key, value in os.environ.items()})
    return values


async def connect(
    target_host: str, settings: Settings, *, namespace: str | None = None, **options: Any
) -> Client:
    """Connect to `target_host` in `namespace`, by default this process's, with its token.

    TLS stays off without TLS settings even when a token is presented, because the local
    frontend is plaintext.
    """
    source = token_source(process_values())
    api_key = await asyncio.to_thread(source.token) if source is not None else None
    client = await Client.connect(
        target_host,
        namespace=namespace or process_namespace(settings),
        tls=tls_config(settings),
        api_key=api_key,
        **options,
    )
    if source is not None:
        _keep_token_fresh(client, source)
    return client


def _keep_token_fresh(client: Client, source: TokenSource) -> None:
    task = asyncio.get_running_loop().create_task(_refresh_token(weakref.ref(client), source))
    _refreshes.add(task)
    task.add_done_callback(_refreshes.discard)


async def _refresh_token(client_ref: weakref.ref[Client], source: TokenSource) -> None:
    while True:
        await asyncio.sleep(TOKEN_REFRESH_SECONDS)
        client = client_ref()
        if client is None:
            return
        try:
            token = await asyncio.to_thread(source.token)
        except Exception as exc:  # noqa: BLE001
            log.error(
                "%s refreshing the Temporal token, so the client keeps the last one",
                type(exc).__name__,
            )
            continue
        if client.api_key != token:
            client.api_key = token
        del client


def for_namespace(client: Client, namespace: str) -> Client:
    """Return a client of `namespace` over the connection and token of `client`."""
    return Client(**{**client.config(), "namespace": namespace})


class TenantClients:
    """The client of each tenant's namespace over one platform connection, made on first use."""

    def __init__(self, client: Client) -> None:
        self._client = client
        self._clients: dict[str, Client] = {}

    def for_tenant(self, tenant: str) -> Client:
        if tenant not in self._clients:
            self._clients[tenant] = for_namespace(self._client, tenant_namespace(tenant))
        return self._clients[tenant]


def exit_without_finalization(code: int) -> NoReturn:
    """End a short-lived Temporal client command once its work is done.

    temporalio 1.34 can abort the process while CPython finalizes, when a native thread is still
    returning a client result into Python (temporalio/sdk-python#300, fixed by #2062 after
    1.35.0). On Fargate this surfaced as exit code 133 after the command succeeded, so the
    command flushes its output and exits without finalization.
    """
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
