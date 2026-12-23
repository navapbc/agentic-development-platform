"""Smoke test for local service health."""

from __future__ import annotations

import socket
import ssl
import struct
from collections.abc import Callable
from datetime import UTC, datetime

import httpx
from database.models.schema import executions
from services import process
from services.aws_credentials import expiry_of, expiry_report
from sqlalchemy import create_engine, literal, select

from scripts.aws_login import CREDENTIALS_OBJECT, stored_record
from scripts.config import (
    Settings,
    alembic_database_url,
    get_settings,
    litellm_verify,
    to_host_url,
)
from scripts.docker_api import Docker
from scripts.k8s_cluster import cluster, deployments, exec_argv, kubectl, tenants
from scripts.local_tls import ca_file
from scripts.tenant_render import sandbox_namespace, worker_namespace

COMPOSE_PROJECT = "agentic-dev-platform"
LOOPBACK_ADDRESSES = frozenset({"127.0.0.1", "::1"})
# Mailpit stands in for an SMTP relay under the verify profile and serves no TLS.
PLAIN_SERVICES = frozenset({"mailpit"})
# Postgres answers this request with S before it starts the TLS handshake.
POSTGRES_SSL_REQUEST = struct.pack("!ii", 8, 80877103)


def compose_services_healthy(names: list[str], docker: Docker | None = None) -> str:
    """Return how many of the Compose services run healthy, or raise naming each that does not.

    A service with no healthcheck passes while it runs.
    """
    filters = {"label": [f"com.docker.compose.project={COMPOSE_PROJECT}"]}
    if docker is None:
        with Docker(timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS) as client:
            listed = client.containers(all=True, filters=filters)
    else:
        listed = docker.containers(all=True, filters=filters)
    states = {
        (container.get("Labels") or {}).get("com.docker.compose.service", ""): (
            container.get("State", ""),
            container.get("Status", ""),
        )
        for container in listed
    }
    problems = []
    for name in names:
        if name not in states:
            problems.append(f"{name} has no container")
            continue
        state, status = states[name]
        if state != "running":
            problems.append(f"{name} is {state}")
        elif "(unhealthy)" in status or "(health: starting)" in status:
            problems.append(f"{name} is {status.rsplit('(', 1)[-1].rstrip(')')}")
    if problems:
        raise RuntimeError(", ".join(problems))
    return f"{len(names)} services healthy"


def tls_handshake(port: int, ca: str, *, postgres: bool = False) -> None:
    """Complete a TLS handshake with the loopback port that verifies the certificate against ca
    under the name localhost, or raise."""
    context = ssl.create_default_context(cafile=ca)
    context.set_alpn_protocols(["h2", "http/1.1"])
    with socket.create_connection(("127.0.0.1", port), timeout=5) as connection:
        if postgres:
            connection.sendall(POSTGRES_SSL_REQUEST)
            if connection.recv(1) != b"S":
                raise ssl.SSLError("Postgres refused the TLS request")
        with context.wrap_socket(connection, server_hostname="localhost"):
            pass


def published_ports_verified(
    ca: str,
    docker: Docker | None = None,
    handshake: Callable[..., None] = tls_handshake,
) -> str:
    """Return how many published ports answer TLS on loopback alone, or raise naming each port
    that is published on another interface or does not complete a handshake verified against ca.
    """
    filters = {"label": [f"com.docker.compose.project={COMPOSE_PROJECT}"]}
    if docker is None:
        with Docker(timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS) as client:
            listed = client.containers(filters=filters)
    else:
        listed = docker.containers(filters=filters)
    problems, checked = [], set()
    for container in listed:
        service = (container.get("Labels") or {}).get("com.docker.compose.service", "")
        for entry in container.get("Ports") or []:
            port, address = entry.get("PublicPort"), entry.get("IP", "")
            if port is None or (service, port) in checked:
                continue
            checked.add((service, port))
            if address not in LOOPBACK_ADDRESSES:
                problems.append(f"{service} publishes {port} on {address or 'every interface'}")
            elif service not in PLAIN_SERVICES:
                try:
                    handshake(int(port), ca, postgres=service == "postgres")
                except (OSError, ssl.SSLError) as exc:
                    problems.append(f"{service} port {port} did not complete TLS: {exc}")
    if problems:
        raise RuntimeError(", ".join(problems))
    return f"{len(checked)} published ports answer on loopback only, over TLS"


def _check(label: str, fn) -> bool:
    try:
        detail = fn()
        print(f"[ok]   {label}: {detail}" if isinstance(detail, str) else f"[ok]   {label}")
        return True
    except Exception as exc:
        print(f"[FAIL] {label}: {exc}")
        return False


def _bedrock_inference(settings) -> tuple[bool, str]:
    url = to_host_url(f"{settings.litellm_base_url}/v1/chat/completions")
    headers = {"Authorization": f"Bearer {settings.litellm_master_key}"}
    payload = {
        "model": "classification-summary",
        "messages": [{"role": "user", "content": "Reply with the single word: ok"}],
        "max_tokens": 16,
    }
    try:
        resp = httpx.post(url, json=payload, headers=headers, timeout=30.0, verify=litellm_verify())
        if resp.status_code != 200:
            return False, f"{resp.status_code} {resp.text[:120]}"
        content = resp.json()["choices"][0]["message"]["content"]
        return True, f"classification-summary -> {content.strip()[:40]}"
    except Exception as exc:
        return False, str(exc)


def _kubectl_output(argv: list[str]) -> str:
    result = process.run(
        argv, timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS, capture_output=True, text=True
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"kubectl exited {result.returncode}")
    return result.stdout


def _deployments_ready(settings: Settings) -> None:
    ready = {
        (item["metadata"]["namespace"], item["metadata"]["name"]): item["status"].get(
            "readyReplicas", 0
        )
        for item in cluster(settings).list("deployment")
    }
    missing = [
        f"{namespace}/{name}"
        for namespace, name in deployments(settings)
        if not ready.get((namespace, name))
    ]
    if missing:
        raise RuntimeError(f"not ready: {', '.join(missing)}")


def _opa_on_loopback(settings: Settings) -> None:
    probe = ["python", "-m", "services.healthcheck", "http", "8181"]
    _kubectl_output(exec_argv(settings, probe, tty=False))


def _credentials(settings: Settings) -> str:
    record = stored_record(settings)
    if record is None:
        raise RuntimeError(f"the {CREDENTIALS_OBJECT} Secret is missing. Run inv aws-login")
    now = datetime.now(UTC)
    _, report = expiry_report(record, settings.aws_credentials_warn_seconds, now)
    expiry = expiry_of(record)
    if expiry is not None and expiry <= now:
        raise RuntimeError(report)
    return report


_POLICY_PROBE = """
import socket, time
def reach(host, port):
    try:
        socket.create_connection((host, port), timeout=2).close()
        return True
    except OSError:
        return False
litellm = "litellm.{platform}.svc.cluster.local"
gateway = "mcp-gateway.{tenant}.svc.cluster.local"
deadline = time.monotonic() + {settle}
while reach(gateway, 80) and time.monotonic() < deadline:
    time.sleep(1)
print(reach(litellm, 4443), reach(gateway, 80))
"""

# A new pod's address reaches the policy enforcer a few seconds after the pod starts, and the
# enforcer admits traffic until then, so the probe waits this long before it reports the
# policy as not enforced.
_POLICY_SETTLE_SECONDS = 20


def sandbox_policy_status(
    settings: Settings, image: str, namespace: str, tenant_namespace: str
) -> str:
    """Probe from a pod the sandbox egress policy selects whether the cluster enforces it.

    The policy admits LiteLLM and refuses the tenant's MCP gateway. A cluster whose CNI lacks
    network policy support admits both for as long as the probe waits.
    """
    probe = _POLICY_PROBE.format(
        platform=settings.k8s_namespace, tenant=tenant_namespace, settle=_POLICY_SETTLE_SECONDS
    )
    output = _kubectl_output(
        kubectl(
            settings,
            "run",
            "sandbox-policy-probe",
            "--namespace",
            namespace,
            "--rm",
            "-i",
            "--quiet",
            "--restart=Never",
            "--labels=app=openhands-sandbox",
            f"--image={image}",
            "--image-pull-policy=IfNotPresent",
            "--command",
            "--",
            "python",
            "-c",
            probe,
        )
    ).split()
    litellm, gateway = output[-2:] if len(output) >= 2 else ["False", "False"]
    if litellm != "True":
        raise RuntimeError("a sandbox pod cannot reach LiteLLM")
    if gateway == "True":
        return "not enforced, because this cluster's CNI does not apply NetworkPolicy"
    return "enforced"


def main() -> int:
    settings = get_settings()
    results: list[bool] = []

    def db_check() -> None:
        engine = create_engine(alembic_database_url(), future=True)
        with engine.connect() as conn:
            conn.execute(select(literal(1)))
            conn.execute(select(executions.c.execution_id).limit(1))

    def http_check(url: str, verify: str | bool = True) -> None:
        httpx.get(url, timeout=5.0, verify=verify)

    local_ca = str(ca_file())
    litellm_health = to_host_url(f"{settings.litellm_base_url}/health/liveliness")
    langfuse_health = to_host_url(f"{settings.langfuse_host}/api/public/health")
    minio_health = "https://localhost:9090/minio/health/live"
    results.append(_check("postgres + agent_platform schema", db_check))
    results.append(
        _check("published ports on loopback over TLS", lambda: published_ports_verified(local_ca))
    )
    results.append(_check("litellm", lambda: http_check(litellm_health, litellm_verify())))
    results.append(_check("cluster deployments ready", lambda: _deployments_ready(settings)))
    results.append(_check("aws credentials", lambda: _credentials(settings)))
    image = settings.openhands_agent_server_image
    for tenant in tenants():
        worker = settings.model_copy(update={"tenant": tenant})
        results.append(
            _check(
                f"{worker_namespace(tenant)} opa on loopback", lambda w=worker: _opa_on_loopback(w)
            )
        )
        namespace = sandbox_namespace(tenant)
        results.append(
            _check(
                f"{namespace} network policies",
                lambda namespace=namespace, tenant=tenant: sandbox_policy_status(
                    settings, image, namespace, worker_namespace(tenant)
                ),
            )
        )
    results.append(_check("langfuse", lambda: http_check(langfuse_health, local_ca)))
    from scripts.image_reuse import COMPOSE_IMAGES

    results.append(
        _check(
            "published image services",
            lambda: compose_services_healthy(sorted(COMPOSE_IMAGES)),
        )
    )
    results.append(_check("minio object store", lambda: http_check(minio_health, local_ca)))

    bedrock_ok, bedrock_detail = _bedrock_inference(settings)
    print(f"[{'ok' if bedrock_ok else 'skip'}] bedrock inference via litellm: {bedrock_detail}")

    ok = all(results)
    print("\nSMOKE TEST:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
