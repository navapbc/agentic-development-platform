"""The certificates the Compose services serve TLS with, issued from the local CA.

`issue` gives each Compose service a server certificate from the local CA that
scripts.slack_poster_tls keeps, for the names its clients reach it by: its Compose service name,
the address the cluster's pods reach a published port on, and localhost and the loopback address,
which host commands and the service's own health check connect to. Each service's directory under
tls_dir() holds the CA and that service's certificates and keys alone, and compose.yaml mounts it
read-only, so no container receives the CA key or another service's key. The ca directory holds
the CA alone, for the clients. The Temporal internode certificate also authenticates its holder as
a client of the internode listeners, which the Temporal UI and admin tools present.

`check` names each certificate that is missing, that the CA did not issue, that names other
hosts, or that is due for renewal, and each platform or tenant setting or rebar store endpoint that
still selects a plain connection, so inv local-up refuses to start the stack without them.

`env` prints the variables a host command reads to verify the local services against the CA,
which inv sets for every command it runs.
"""

from __future__ import annotations

import argparse
import os
import shlex
import ssl
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from services.server_tls import LOOPBACK

from scripts.slack_poster_tls import (
    CA_CERTIFICATE,
    current_leaf,
    leaf_files,
    local_ca,
    local_material,
    state_dir,
)

CA_DIRECTORY = "ca"
HOST_BUNDLE = "host-bundle.pem"
# The roots a host command trusted before inv pointed SSL_CERT_FILE at the host bundle.
SYSTEM_ROOTS_SETTING = "LOCAL_TLS_SYSTEM_ROOTS"
HOST_SETTINGS = (
    "PGSSLMODE",
    "PGSSLROOTCERT",
    "TEMPORAL_TLS_CA",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "AWS_CA_BUNDLE",
    SYSTEM_ROOTS_SETTING,
)
LOCALHOST = "localhost"
VERIFY_FULL = "verify-full"
LOG = "[local-tls]"
REMEDY = (
    "Run `uv run python -m scripts.local_tls issue` for a missing certificate, and change each "
    "setting as config/local/platform.env.example shows."
)


@dataclass(frozen=True)
class Leaf:
    """A server certificate of a Compose service, kept in the service's directory."""

    service: str
    name: str
    published: bool = False
    client_auth: bool = False

    def names(self, address: str) -> list[str]:
        hosts = [self.service, *([address] if self.published else []), LOCALHOST, LOOPBACK]
        return list(dict.fromkeys(hosts))


LEAVES = (
    Leaf("postgres", "postgres", published=True),
    Leaf("temporal", "frontend", published=True),
    Leaf("temporal", "internode", client_auth=True),
    Leaf("temporal-ui", "temporal-ui"),
    Leaf("clickhouse", "clickhouse"),
    Leaf("redis", "redis"),
    Leaf("minio", "minio", published=True),
    Leaf("langfuse-web", "langfuse-web", published=True),
    Leaf("repo-intelligence", "repo-intelligence", published=True),
    Leaf("otel-collector", "otel-collector", published=True),
    Leaf("tempo", "tempo"),
    Leaf("prometheus", "prometheus"),
    Leaf("grafana", "grafana"),
    Leaf("registry", "registry", published=True),
)

TLS_URL_SETTINGS = (
    "LANGFUSE_HOST",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "SANDBOX_TRANSFER_ENDPOINT_URL",
    "EVIDENCE_OBJECT_STORE_ENDPOINT_URL",
    "REPO_INTELLIGENCE_URL",
)
REBAR_STORE_AWS_CONFIG = "rebar-store-aws-config"
REBAR_STORE_ENDPOINT = "endpoint_url"


def tls_dir() -> Path:
    return state_dir().parent / "local-tls"


def ca_file(directory: Path | None = None) -> Path:
    return (directory or tls_dir()) / CA_DIRECTORY / CA_CERTIFICATE


def _write(path: Path, data: str, mode: int) -> None:
    if path.is_file() and path.read_text(encoding="utf-8") == data:
        return
    path.touch(mode=mode, exist_ok=True)
    path.chmod(mode)
    path.write_text(data, encoding="utf-8")


def _system_roots() -> str:
    """Return the roots a host command trusts without the local CA, from the SSL_CERT_FILE the
    shell set, the interpreter's default bundle, or certifi."""
    original = os.environ.get(SYSTEM_ROOTS_SETTING, "")
    configured = os.environ.get("SSL_CERT_FILE", "")
    default = ssl.get_default_verify_paths().cafile or ""
    for candidate in (original, configured, default):
        if candidate and Path(candidate).is_file() and Path(candidate).name != HOST_BUNDLE:
            return Path(candidate).read_text(encoding="utf-8")
    import certifi

    return Path(certifi.where()).read_text(encoding="utf-8")


def issue(address: str, *, directory: Path | None = None, ca_directory: Path | None = None) -> None:
    """Write the CA and every Compose service's certificates, issuing each certificate only when
    it is missing or due for renewal or names other hosts."""
    directory = directory or tls_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    _, ca = local_ca(directory=ca_directory)
    ca_pem = ca.public_bytes(serialization.Encoding.PEM).decode()
    for service in sorted({leaf.service for leaf in LEAVES} | {CA_DIRECTORY}):
        (directory / service).mkdir(mode=0o755, exist_ok=True)
        _write(directory / service / CA_CERTIFICATE, ca_pem, 0o644)
    for leaf in LEAVES:
        local_material(
            leaf.names(address),
            directory=ca_directory,
            leaf=leaf.name,
            leaf_directory=directory / leaf.service,
            client_auth=leaf.client_auth,
        )
    _write(directory / HOST_BUNDLE, f"{_system_roots().rstrip()}\n{ca_pem}", 0o644)


def missing_certificates(
    address: str, *, directory: Path | None = None, ca_directory: Path | None = None
) -> list[str]:
    """Name each CA copy and certificate under directory that the services cannot serve."""
    directory = directory or tls_dir()
    ca_path = (ca_directory or state_dir()) / CA_CERTIFICATE
    if not ca_path.is_file():
        return [str(ca_path)]
    from cryptography import x509

    ca = x509.load_pem_x509_certificate(ca_path.read_bytes())
    ca_pem = ca.public_bytes(serialization.Encoding.PEM).decode()
    problems = [
        str(directory / service / CA_CERTIFICATE)
        for service in sorted({leaf.service for leaf in LEAVES} | {CA_DIRECTORY})
        if not (directory / service / CA_CERTIFICATE).is_file()
        or (directory / service / CA_CERTIFICATE).read_text(encoding="utf-8") != ca_pem
    ]
    for leaf in LEAVES:
        current = current_leaf(
            directory / leaf.service,
            ca,
            leaf.names(address),
            leaf=leaf.name,
            client_auth=leaf.client_auth,
        )
        if current is None:
            problems.append(str(directory / leaf.service / leaf_files(leaf.name)[0]))
    return problems


def plaintext_settings(
    platform: tuple[str, Mapping[str, str | None]],
    tenants: Mapping[str, Mapping[str, str | None]],
) -> list[str]:
    """Name each setting of the platform and tenant settings files that selects a plain or
    unverified connection to a local service."""
    source, values = platform
    problems = []
    for name, settings in {source: values, **tenants}.items():
        for key in TLS_URL_SETTINGS:
            if (settings.get(key) or "").strip().lower().startswith("http://"):
                problems.append(f"{name} sets {key} to an http:// address. Use https://.")
        if (settings.get("GATE_REGISTRY_TLS_VERIFY") or "").strip().lower() == "false":
            problems.append(f"{name} sets GATE_REGISTRY_TLS_VERIFY=false. Set it to true.")
    if (values.get("PGSSLMODE") or "").strip() != VERIFY_FULL:
        problems.append(f"{source} needs PGSSLMODE={VERIFY_FULL}.")
    if not (values.get("TEMPORAL_TLS_SERVER_NAME") or "").strip():
        problems.append(f"{source} needs TEMPORAL_TLS_SERVER_NAME=temporal.")
    return problems


def plaintext_store_endpoints(path: Path) -> list[str]:
    """Name each http:// endpoint_url of the rebar store AWS config, which the local MinIO refuses
    because it serves TLS alone."""
    if not path.is_file():
        return []
    endpoints = []
    for line in path.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        value = value.strip()
        if key.strip() == REBAR_STORE_ENDPOINT and value.lower().startswith("http://"):
            endpoints.append(value)
    return [
        f"{path} sets {REBAR_STORE_ENDPOINT} to {value}. Use https://{value[len('http://') :]}."
        for value in dict.fromkeys(endpoints)
    ]


def problems(address: str) -> list[str]:
    """Name each certificate the Compose services lack, each setting that selects a plain
    connection, and each http:// rebar store endpoint, which inv local-up refuses to start the
    stack with."""
    from services.integration.credentials import env_config_dir

    return [
        *missing_certificates(address),
        *plaintext_settings(*_settings_files()),
        *plaintext_store_endpoints(env_config_dir() / REBAR_STORE_AWS_CONFIG),
    ]


def host_environment(directory: Path | None = None) -> dict[str, str]:
    """Return the variables a host command verifies the local services with, or none before
    `issue` has written the CA."""
    directory = directory or tls_dir()
    ca, bundle = ca_file(directory), directory / HOST_BUNDLE
    if not ca.is_file() or not bundle.is_file():
        return {}
    return {
        "PGSSLMODE": VERIFY_FULL,
        "PGSSLROOTCERT": str(ca),
        "TEMPORAL_TLS_CA": str(ca),
        "SSL_CERT_FILE": str(bundle),
        "REQUESTS_CA_BUNDLE": str(bundle),
        "AWS_CA_BUNDLE": str(bundle),
    }


def _settings_files() -> tuple[tuple[str, dict[str, str | None]], dict[str, dict[str, str | None]]]:
    from dotenv import dotenv_values

    from scripts.env_file import platform_env_path

    platform = platform_env_path()
    tenants = platform.parent / "tenants"
    files = sorted(tenants.glob("*.env")) if tenants.is_dir() else []
    return (str(platform), dict(dotenv_values(platform))), {
        str(path): dict(dotenv_values(path))
        for path in files
        if not path.name.endswith(".example.env")
    }


def _report(found: Iterable[str], remedy: str) -> int:
    listed = list(found)
    for problem in listed:
        print(f"{LOG} {problem}")
    if listed:
        print(f"{LOG} {remedy}")
    return 1 if listed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("issue", "Issue the CA and the certificates each Compose service lacks."),
        ("check", "Refuse when a certificate or a plain-connection setting is in the way."),
        ("env", "Print the variables a host command verifies the local services with."),
    ):
        commands.add_parser(name, help=text)
    args = parser.parse_args(argv)
    if args.command == "env":
        for key, value in host_environment().items():
            print(f"export {key}={shlex.quote(value)}")
        return 0

    from scripts.config import get_settings

    address = get_settings().k8s_compose_address
    if args.command == "issue":
        issue(address)
        print(f"{LOG} the Compose service certificates are current in {tls_dir()}")
        return 0
    return _report(problems(address), REMEDY)


if __name__ == "__main__":
    raise SystemExit(main())
