"""Derive the local cluster's environment from the platform settings and the compose ports.

The in-cluster workers read the settings the compose services read from
config/local/platform.env, with each compose service address replaced by the address the pods
reach the compose stack on and the port compose publishes. LiteLLM runs in the cluster under the
same Service name and keeps its keys and spend in the litellm database on the compose Postgres
server, and OPA runs beside the activity worker on loopback. Settings that only name a
workstation resource, such as the AWS profile or a kubeconfig, are dropped.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit

from services import process

from scripts.config import Settings

IN_CLUSTER_SERVICES = frozenset({"litellm"})
LOOPBACK_SERVICES = frozenset({"opa"})
LITELLM_DATABASE = "litellm"
# The ConfigMap of the local CA in the platform namespace, which LiteLLM mounts here to verify
# Postgres and Langfuse.
LOCAL_CA = "local-ca"
LOCAL_CA_FILE = "/etc/local-ca/ca.pem"
# Prisma reads the CA from sslcert and with sslaccept=strict verifies the certificate and its name.
LITELLM_DATABASE_TLS = f"sslmode=require&sslaccept=strict&sslcert={LOCAL_CA_FILE}"
WORKSTATION_SETTINGS = frozenset(
    {
        "AWS_PROFILE",
        "PLATFORM_AWS_PROFILE",
        "AWS_CONFIG_FILE",
        "AWS_SHARED_CREDENTIALS_FILE",
        "KUBECONFIG",
        "COMPOSE_FILE",
        "COMPOSE_PROJECT_NAME",
        "REPOSITORY_ROOT",
        "EXECUTION_WORKSPACE_ROOT",
    }
)
_ADDRESS = re.compile(r"(?P<lead>^|[/@])(?P<host>[a-z][a-z0-9-]*):(?P<port>\d+)")


@dataclass(frozen=True)
class ComposeNetwork:
    """The compose services and the host port each published container port maps to."""

    services: frozenset[str]
    ports: Mapping[str, Mapping[int, int]]

    def published(self, service: str, port: int) -> int | None:
        return self.ports.get(service, {}).get(port)


@dataclass
class Rewrite:
    values: dict[str, str] = field(default_factory=dict)
    unreachable: set[str] = field(default_factory=set)


def compose_network(compose_config: Mapping) -> ComposeNetwork:
    services = compose_config.get("services") or {}
    ports: dict[str, dict[int, int]] = {}
    for name, service in services.items():
        for entry in service.get("ports") or []:
            published = entry.get("published")
            if published in (None, ""):
                continue
            ports.setdefault(name, {})[int(entry["target"])] = int(published)
    return ComposeNetwork(services=frozenset(services), ports=ports)


def rewrite_address(value: str, network: ComposeNetwork, address: str) -> tuple[str, set[str]]:
    """Point every compose service address in value at the address pods reach it on."""
    unreachable: set[str] = set()

    def replace(match: re.Match[str]) -> str:
        host, port = match["host"], int(match["port"])
        if host in IN_CLUSTER_SERVICES:
            return match[0]
        if host in LOOPBACK_SERVICES:
            return f"{match['lead']}127.0.0.1:{port}"
        published = network.published(host, port)
        if published is None:
            if host in network.services:
                unreachable.add(f"{host}:{port}")
            return match[0]
        return f"{match['lead']}{address}:{published}"

    return _ADDRESS.sub(replace, value), unreachable


def qualify_in_cluster_services(value: str, namespace: str) -> str:
    """Name each in-cluster service in value by its cluster DNS name in the platform namespace.

    A pod outside the platform namespace, such as a tenant's worker, resolves only that name.
    """

    def replace(match: re.Match[str]) -> str:
        if match["host"] not in IN_CLUSTER_SERVICES:
            return match[0]
        return f"{match['lead']}{match['host']}.{namespace}.svc.cluster.local:{match['port']}"

    return _ADDRESS.sub(replace, value)


def rewrite_env(env: Mapping[str, str | None], network: ComposeNetwork, address: str) -> Rewrite:
    result = Rewrite()
    for key, raw in env.items():
        if key in WORKSTATION_SETTINGS or raw is None:
            continue
        value, unreachable = rewrite_address(raw, network, address)
        if "\n" in value:
            raise ValueError(f"{key} holds a multi-line value, which a kustomize env file cannot")
        result.values[key] = value
        result.unreachable |= {f"{key} -> {target}" for target in unreachable}
    _rewrite_smtp_host(result, network, address)
    return result


def _rewrite_smtp_host(result: Rewrite, network: ComposeNetwork, address: str) -> None:
    host = result.values.get("SMTP_HOST", "")
    if host not in network.services or host in IN_CLUSTER_SERVICES:
        return
    port = int(result.values.get("SMTP_PORT") or Settings.model_fields["smtp_port"].default)
    published = network.published(host, port)
    if published is None:
        result.unreachable.add(f"SMTP_HOST -> {host}:{port}")
        return
    result.values["SMTP_HOST"] = address
    result.values["SMTP_PORT"] = str(published)


def endpoint_values(settings: Settings, network: ComposeNetwork, address: str) -> dict[str, str]:
    """Return the endpoints the workload manifests read from the agentic-platform map, the compose
    services at the address the cluster reaches them by and the coordination service at its
    in-cluster name."""
    from services.orchestration.coordination_client import coordination_url

    def endpoint(service: str, port: int, scheme: str = "https://") -> str:
        published = network.published(service, port)
        if published is None:
            raise ValueError(
                f"compose does not publish {service} port {port}, which the cluster reaches"
            )
        return f"{scheme}{address}:{published}"

    return {
        "repo_intelligence_url": endpoint("repo-intelligence", 8120),
        "coordination_url": coordination_url(settings),
        "temporal_host": endpoint("temporal", 7233, scheme=""),
    }


def litellm_database_url(database_url: str) -> str:
    """Return the Prisma URL of the LiteLLM database on the server and role of database_url,
    which connects over TLS and verifies the server against the local CA."""
    if not database_url:
        return ""
    parts = urlsplit(database_url)
    return urlunsplit(
        ("postgresql", parts.netloc, f"/{LITELLM_DATABASE}", LITELLM_DATABASE_TLS, "")
    )


def _as_database_owner(database_url: str, env: Mapping[str, str]) -> str:
    """Return database_url as the Compose Postgres superuser, which owns the LiteLLM database.

    DATABASE_URL names the platform login, which may not create LiteLLM's tables.
    """
    password = env.get("POSTGRES_PASSWORD")
    if not database_url or not password:
        return database_url
    parts = urlsplit(database_url)
    user = env.get("POSTGRES_USER") or "platform"
    host = parts.netloc.rpartition("@")[2]
    return urlunsplit(parts._replace(netloc=f"{user}:{password}@{host}"))


def workload_secret_values(
    env: Mapping[str, str], network: ComposeNetwork, address: str
) -> dict[str, str]:
    database_url, _ = rewrite_address(env.get("DATABASE_URL", ""), network, address)
    return {
        "database_url": database_url,
        "litellm_database_url": litellm_database_url(_as_database_owner(database_url, env)),
    }


def compose_config(files: list[str]) -> dict:
    from scripts.env_file import platform_env_path

    arguments = [part for name in files for part in ("-f", name)]
    result = process.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(platform_env_path()),
            *arguments,
            "config",
            "--format",
            "json",
        ],
        timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)
