"""TLS, namespace, and token selection for the single Temporal connection helper."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import cast

import pytest
from scripts.config import Settings, settings_from
from services import temporal_client
from services.identity.local_issuer import LocalIssuerVerifier
from services.orchestration.task_queues import PLATFORM_ONLY_MESSAGES, tenant_namespace
from temporalio.client import Client
from temporalio.service import ServiceClient, TLSConfig

REPO_ROOT = Path(__file__).resolve().parents[2]
CA_PEM = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
AUTHORIZER = REPO_ROOT / "docker" / "temporal-server" / "authorizer.go"


def _settings(**values: str) -> Settings:
    return settings_from(None, **values)


@pytest.fixture(autouse=True)
def _no_process_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        temporal_client.CREDENTIAL_FILE_SETTING,
        temporal_client.WEB_IDENTITY_AUDIENCE_SETTING,
        temporal_client.LOCAL_ISSUER_KEY_SETTING,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(temporal_client, "settings_files", lambda: ())


class _ConnectedClient:
    def __init__(self, options: dict) -> None:
        self.options = options
        self.api_key = options.get("api_key")


def _record_connects(monkeypatch: pytest.MonkeyPatch) -> list[_ConnectedClient]:
    connected: list[_ConnectedClient] = []

    async def _connect(target_host: str, **kwargs):
        client = _ConnectedClient(kwargs)
        connected.append(client)
        return client

    monkeypatch.setattr(temporal_client.Client, "connect", _connect)
    return connected


def test_tls_is_off_without_either_setting() -> None:
    assert temporal_client.tls_config(_settings()) is False


def test_an_inline_ca_bundle_verifies_the_frontend_under_the_server_name() -> None:
    tls = temporal_client.tls_config(
        _settings(temporal_tls_ca=CA_PEM, temporal_tls_server_name="frontend.temporal.internal")
    )

    assert tls == TLSConfig(
        server_root_ca_cert=CA_PEM.strip().encode(), domain="frontend.temporal.internal"
    )


def test_a_ca_path_is_read_from_the_file(tmp_path) -> None:
    bundle = tmp_path / "ca.pem"
    bundle.write_text(CA_PEM, encoding="utf-8")

    tls = temporal_client.tls_config(_settings(temporal_tls_ca=str(bundle)))

    assert tls == TLSConfig(server_root_ca_cert=CA_PEM.encode(), domain=None)


def test_a_server_name_alone_uses_the_system_trust_store() -> None:
    tls = temporal_client.tls_config(_settings(temporal_tls_server_name="temporal.example.com"))

    assert tls == TLSConfig(server_root_ca_cert=None, domain="temporal.example.com")


def test_a_ca_path_that_is_not_a_file_is_refused(tmp_path) -> None:
    with pytest.raises(ValueError, match="TEMPORAL_TLS_CA names"):
        temporal_client.tls_config(_settings(temporal_tls_ca=str(tmp_path / "missing.pem")))


async def test_connect_dials_the_target_in_the_namespace_with_the_tls_choice(monkeypatch) -> None:
    calls: list[tuple[str, dict]] = []

    async def _connect(target_host: str, **kwargs):
        calls.append((target_host, kwargs))
        return "client"

    monkeypatch.setattr(temporal_client.Client, "connect", _connect)

    client = await temporal_client.connect(
        "temporal-nlb:7233",
        _settings(temporal_tls_server_name="frontend.temporal.internal"),
        interceptors=["tracing"],
    )

    assert client == "client"
    [(target, options)] = calls
    assert target == "temporal-nlb:7233"
    assert options["namespace"] == "platform"
    assert options["tls"] == TLSConfig(domain="frontend.temporal.internal")
    assert options["interceptors"] == ["tracing"]


async def test_connect_keeps_tls_off_locally(monkeypatch) -> None:
    calls: list[dict] = []

    async def _connect(target_host: str, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(temporal_client.Client, "connect", _connect)

    await temporal_client.connect("localhost:7233", _settings())

    assert calls[0]["tls"] is False


def test_no_client_connects_outside_the_helper() -> None:
    helper = REPO_ROOT / "services" / "temporal_client.py"
    offenders = [
        f"{path.relative_to(REPO_ROOT)}:{number}"
        for root in ("services", "scripts", "adapters", "database")
        for path in sorted((REPO_ROOT / root).rglob("*.py"))
        if path != helper
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if re.search(r"\bClient\.connect\(", line)
    ]

    assert offenders == []


SKIPPED_DIRECTORIES = {".git", ".venv", ".mypy_cache", ".ruff_cache", "__pycache__", "node_modules"}


def test_no_client_connects_outside_the_helper_anywhere_in_the_repository() -> None:
    helper = REPO_ROOT / "services" / "temporal_client.py"
    offenders = [
        f"{path.relative_to(REPO_ROOT)}:{number}"
        for path in sorted(REPO_ROOT.rglob("*.py"))
        if path != helper and not SKIPPED_DIRECTORIES & set(path.relative_to(REPO_ROOT).parts)
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if re.search(r"\bClient\.connect\(", line)
    ]

    assert offenders == []


def test_a_finished_command_flushes_its_output_before_skipping_finalization(monkeypatch) -> None:
    import io
    import os

    from services import temporal_client

    events: list[str] = []

    class _Stream(io.StringIO):
        def __init__(self, name: str) -> None:
            super().__init__()
            self._name = name

        def flush(self) -> None:
            events.append(f"flush {self._name}")

    monkeypatch.setattr("sys.stdout", _Stream("stdout"))
    monkeypatch.setattr("sys.stderr", _Stream("stderr"))
    monkeypatch.setattr(os, "_exit", lambda code: events.append(f"exit {code}"))

    temporal_client.exit_without_finalization(3)

    assert events[-1] == "exit 3"
    assert {"flush stdout", "flush stderr"} <= set(events[:-1])


async def test_a_tenant_process_connects_to_its_tenant_namespace(monkeypatch) -> None:
    connected = _record_connects(monkeypatch)

    await temporal_client.connect("temporal:7233", _settings(tenant="adp"))

    assert connected[0].options["namespace"] == "tenant-adp"


async def test_a_platform_process_connects_to_the_platform_namespace_or_the_tenant_it_names(
    monkeypatch,
) -> None:
    connected = _record_connects(monkeypatch)

    await temporal_client.connect("temporal:7233", _settings(tenant=""))
    await temporal_client.connect(
        "temporal:7233", _settings(tenant=""), namespace=tenant_namespace("beta")
    )

    assert [client.options["namespace"] for client in connected] == ["platform", "tenant-beta"]


async def test_a_process_without_credentials_presents_no_token(monkeypatch) -> None:
    connected = _record_connects(monkeypatch)

    await temporal_client.connect("localhost:7233", _settings())

    assert connected[0].options["api_key"] is None
    assert connected[0].options["tls"] is False


async def test_a_pod_presents_its_projected_token_and_picks_up_the_rotated_file(
    monkeypatch, tmp_path
) -> None:
    token_file = tmp_path / "token"
    token_file.write_text("first-token\n", encoding="utf-8")
    monkeypatch.setenv(temporal_client.CREDENTIAL_FILE_SETTING, str(token_file))
    monkeypatch.setattr(temporal_client, "TOKEN_REFRESH_SECONDS", 0.01)
    connected = _record_connects(monkeypatch)

    client = await temporal_client.connect("temporal:7233", _settings(tenant="adp"))
    token_file.write_text("second-token\n", encoding="utf-8")
    for _ in range(100):
        if client.api_key == "second-token":
            break
        await asyncio.sleep(0.01)

    assert connected[0].options["api_key"] == "first-token"
    assert client.api_key == "second-token"
    assert connected[0].options["tls"] is False


async def test_a_local_platform_process_presents_a_local_issuer_token_for_temporal(
    monkeypatch,
) -> None:
    monkeypatch.setenv(temporal_client.LOCAL_ISSUER_KEY_SETTING, "local-issuer-key")
    connected = _record_connects(monkeypatch)

    await temporal_client.connect("temporal:7233", _settings())

    verifier = LocalIssuerVerifier(
        "local-issuer-key", temporal_client.TEMPORAL_AUDIENCE, {temporal_client.LOCAL_WORKLOAD}
    )
    assert verifier.principal(connected[0].options["api_key"]).tenant is None


async def test_an_ecs_platform_process_presents_its_web_identity_token(monkeypatch) -> None:
    requests: list[dict] = []

    class _Sts:
        def get_web_identity_token(self, **request):
            requests.append(request)
            return {"WebIdentityToken": "web-identity-token"}

    monkeypatch.setenv(temporal_client.WEB_IDENTITY_AUDIENCE_SETTING, "temporal")
    monkeypatch.setattr("boto3.client", lambda service, **_: _Sts())
    connected = _record_connects(monkeypatch)

    await temporal_client.connect("temporal:7233", _settings())

    assert connected[0].options["api_key"] == "web-identity-token"
    assert requests[0]["Audience"] == ["temporal"]


def test_a_namespace_client_shares_the_connection_and_its_token() -> None:
    service = object()
    platform = Client(cast(ServiceClient, service), namespace="platform")
    clients = temporal_client.TenantClients(platform)

    adp = clients.for_tenant("adp")

    assert adp.namespace == "tenant-adp"
    assert adp.service_client is service
    assert clients.for_tenant("adp") is adp


def test_the_go_and_python_platform_only_message_names_are_equal() -> None:
    block = re.search(
        r"var platformOnlyMessageNames = \[\]string\{(.*?)\}",
        AUTHORIZER.read_text(encoding="utf-8"),
        re.DOTALL,
    )
    assert block is not None

    assert set(re.findall(r'"([^"]+)"', block.group(1))) == set(PLATFORM_ONLY_MESSAGES)
