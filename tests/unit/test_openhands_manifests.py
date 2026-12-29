"""OpenHands sandbox manifests: image pinning, default-deny egress, and allowed targets."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from openhands.runtime.provisioner import (
    NODE_POOL_LABEL,
    PATCH_EXTRACTION_TIMEOUT_SECONDS,
    SANDBOX_READY_TIMEOUT_SECONDS,
    SANDBOX_TAINT_KEY,
    SandboxSpec,
    WorkspaceBinding,
    _free_port,
    _http_ready,
    build_pod_manifest,
    claim_request,
)
from tests.support import TLS_SIDECAR_IMAGE

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFESTS = REPO_ROOT / "openhands"
POLICIES = MANIFESTS / "policies"


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def test_http_ready_detects_a_serving_endpoint() -> None:
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert _http_ready(port) is True
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_http_ready_false_when_nothing_listens() -> None:
    assert _http_ready(_free_port()) is False


def test_pod_hardens_the_agent_server_container() -> None:
    built = build_pod_manifest(
        SandboxSpec(tls_sidecar_image=TLS_SIDECAR_IMAGE, execution_id="exec-1", image="img")
    )
    container = built["spec"]["containers"][0]
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "runAsNonRoot": True,
        "runAsUser": 10001,
        "runAsGroup": 10001,
        "capabilities": {"drop": ["ALL"]},
    }
    assert built["spec"]["securityContext"] == {"seccompProfile": {"type": "RuntimeDefault"}}
    assert container["readinessProbe"]["exec"]["command"][-1].endswith(":8000/health")
    assert "runtimeClassName" not in built["spec"]


class _ReadyClaims:
    def __init__(self) -> None:
        self.requests: list = []

    async def wait_for_pool(self, namespace: str, name: str) -> None:
        return None

    async def create(self, request) -> None:
        self.requests.append(request)

    async def get(self, namespace: str, name: str):
        from openhands.runtime.sandbox_tls import service_name
        from services.orchestration.sandbox_claims import ClaimState

        return ClaimState(ready=True, service_fqdn=service_name(name, namespace))

    async def delete(self, namespace: str, name: str, **kwargs) -> bool:
        return True


@pytest.mark.parametrize("max_wall_clock_seconds", [60.0, 1800.0, 7200.5])
async def test_the_sandbox_claim_deadline_outlasts_every_bounded_phase(
    max_wall_clock_seconds: float,
) -> None:
    from openhands.runtime.conversation import FakeConversationDriver
    from openhands.runtime.provisioner import KubernetesSandboxProvisioner
    from openhands.runtime.runtime import SandboxRuntime
    from tests.support import hermetic_settings

    claims = _ReadyClaims()
    provisioner = KubernetesSandboxProvisioner(
        ready_timeout_seconds=SANDBOX_READY_TIMEOUT_SECONDS,
        poll_interval_seconds=0.0,
        claims=cast(Any, claims),
    )
    runtime = SandboxRuntime.from_settings(
        provisioner,
        FakeConversationDriver(),
        hermetic_settings(openhands_max_wall_clock_seconds=max_wall_clock_seconds),
    )
    started = datetime.now(UTC)

    await runtime.run_implementation(execution_id="exec-1", task="t")

    lifetime = (claims.requests[0].shutdown_time - started).total_seconds()
    assert lifetime >= (
        SANDBOX_READY_TIMEOUT_SECONDS + max_wall_clock_seconds + PATCH_EXTRACTION_TIMEOUT_SECONDS
    )


def test_builder_swaps_runtime_class_without_touching_the_pod_shape() -> None:
    hardened = build_pod_manifest(
        SandboxSpec(
            tls_sidecar_image=TLS_SIDECAR_IMAGE,
            execution_id="exec-1",
            image="img",
            runtime_class="gvisor",
        )
    )
    assert hardened["spec"]["runtimeClassName"] == "gvisor"


def test_the_agent_server_verifies_litellm_against_the_platform_ca_alone() -> None:
    built = build_pod_manifest(
        SandboxSpec(tls_sidecar_image=TLS_SIDECAR_IMAGE, execution_id="exec-1", image="img")
    )
    container = built["spec"]["containers"][0]

    assert {"name": "SSL_VERIFY", "value": "/etc/litellm-ca/ca.pem"} in container["env"]
    assert {"name": "litellm-ca", "mountPath": "/etc/litellm-ca", "readOnly": True} in container[
        "volumeMounts"
    ]
    assert {"name": "litellm-ca", "configMap": {"name": "litellm-ca"}} in built["spec"]["volumes"]


def test_the_pod_writes_only_to_scratch_volumes() -> None:
    built = build_pod_manifest(
        SandboxSpec(tls_sidecar_image=TLS_SIDECAR_IMAGE, execution_id="exec-1", image="img")
    )
    container = built["spec"]["containers"][0]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    writable = [mount for mount in container["volumeMounts"] if not mount.get("readOnly")]
    volumes = {volume["name"]: volume for volume in built["spec"]["volumes"]}
    assert all(volumes[mount["name"]]["emptyDir"] == {} for mount in writable)
    assert {mount["mountPath"] for mount in writable} == {
        "/home/sandbox",
        "/home/sandbox/.tmp",
        "/workspace",
    }
    assert {"name": "HOME", "value": "/home/sandbox"} in container["env"]
    assert {"name": "TMPDIR", "value": "/home/sandbox/.tmp"} in container["env"]
    assert {"name": "TMUX_TMPDIR", "value": "/home/sandbox/.tmp"} in container["env"]


def test_pod_binds_an_ephemeral_workspace_volume() -> None:
    built = build_pod_manifest(
        SandboxSpec(
            tls_sidecar_image=TLS_SIDECAR_IMAGE,
            execution_id="exec-1",
            image="img",
            workspace=WorkspaceBinding(),
        )
    )
    container = built["spec"]["containers"][0]
    volume = built["spec"]["volumes"][-1]
    mount = container["volumeMounts"][-1]
    assert volume["emptyDir"] == {}
    assert volume["name"] == mount["name"] == "agent-workspace"
    assert mount["mountPath"] == "/workspace"
    assert "subPath" not in mount
    assert container["workingDir"] == "/workspace"
    assert {"name": "WORKSPACE_BASE", "value": "/workspace"} in container["env"]


def test_pod_workspace_honours_a_custom_mount_path() -> None:
    built = build_pod_manifest(
        SandboxSpec(
            tls_sidecar_image=TLS_SIDECAR_IMAGE,
            execution_id="exec-1",
            image="img",
            workspace=WorkspaceBinding(mount_path="/repo"),
        )
    )
    container = built["spec"]["containers"][0]
    volume = built["spec"]["volumes"][-1]
    assert volume["emptyDir"] == {}
    assert container["volumeMounts"][-1]["mountPath"] == "/repo"
    assert container["workingDir"] == "/repo"


def test_default_deny_policy_blocks_all_egress() -> None:
    policy = _load(POLICIES / "networkpolicy-default-deny-egress.yaml")
    assert policy["kind"] == "NetworkPolicy"
    assert policy["spec"]["policyTypes"] == ["Egress"]
    assert policy["spec"]["egress"] == []
    assert policy["spec"]["podSelector"]["matchLabels"]["app"] == "openhands-sandbox"


def test_allow_policy_permits_only_dns_litellm_and_mediators() -> None:
    policy = _load(POLICIES / "networkpolicy-allow-egress.yaml")
    assert policy["spec"]["policyTypes"] == ["Egress"]
    selectors = []
    for rule in policy["spec"]["egress"]:
        for target in rule["to"]:
            namespace = target.get("namespaceSelector", {}).get("matchLabels", {})
            pod_selector = target.get("podSelector", {}).get("matchLabels", {})
            selectors.append((namespace.get("kubernetes.io/metadata.name"), pod_selector))
    assert ("kube-system", {"k8s-app": "kube-dns"}) in selectors
    assert ("agentic-dev-platform", {"app.kubernetes.io/name": "litellm"}) in selectors
    assert (None, {"agentic-dev-platform/mediator": "true"}) in selectors


def test_security_group_policy_targets_the_sandbox_pods() -> None:
    policy = _load(POLICIES / "securitygrouppolicy.yaml")
    assert policy["kind"] == "SecurityGroupPolicy"
    assert policy["apiVersion"].startswith("vpcresources.k8s.aws/")
    assert policy["spec"]["podSelector"]["matchLabels"]["app"] == "openhands-sandbox"


def _certificate():
    from openhands.runtime.sandbox_tls import SandboxAuthority

    return SandboxAuthority("agent-sandbox").issue("agent-sandbox-exec-1", datetime.now(UTC))


def test_the_run_settings_reach_the_agent_server_and_the_tls_key_the_sidecar_alone() -> None:
    spec = SandboxSpec(
        tls_sidecar_image=TLS_SIDECAR_IMAGE,
        execution_id="exec-1",
        image="agent-server:test",
        session_api_key="k" * 40,
    )
    certificate = _certificate()

    request = claim_request(spec, certificate, now=datetime.now(UTC))
    containers = build_pod_manifest(spec)["spec"]["containers"]

    assert request.env == {}
    assert request.container_env["agent-server"]["SESSION_API_KEY"] == "k" * 40
    assert request.container_env["tls-sidecar"] == {
        "TLS_SIDECAR_CERTIFICATE": certificate.certificate_pem,
        "TLS_SIDECAR_KEY": certificate.key_pem,
    }
    assert all(
        variable["name"] not in ("SESSION_API_KEY", "TLS_SIDECAR_KEY")
        for container in containers
        for variable in container.get("env", [])
    )
    assert {
        "name": "TLS_SIDECAR_KEY",
        "value": certificate.key_pem,
        "containerName": "tls-sidecar",
    } in request.manifest()["spec"]["env"]


def test_the_pod_serves_the_agent_server_only_through_the_tls_sidecar() -> None:
    agent, sidecar = build_pod_manifest(
        SandboxSpec(tls_sidecar_image=TLS_SIDECAR_IMAGE, execution_id="exec-1", image="img")
    )["spec"]["containers"]

    assert agent["args"] == ["--host", "127.0.0.1", "--port", "8000"]
    assert "ports" not in agent
    assert sidecar["image"] == TLS_SIDECAR_IMAGE
    assert sidecar["ports"] == [{"name": "https", "containerPort": 8443}]
    assert sidecar["args"][sidecar["args"].index("-upstream") + 1] == "http://127.0.0.1:8000"
    assert sidecar["securityContext"]["readOnlyRootFilesystem"] is True


def test_a_sandbox_pod_without_the_tls_sidecar_image_is_refused() -> None:
    with pytest.raises(ValueError, match="SANDBOX_TLS_SIDECAR_IMAGE is empty"):
        build_pod_manifest(SandboxSpec(execution_id="exec-1", image="img"))


def test_the_sandbox_pod_lands_on_the_tainted_node_pool() -> None:
    spec = build_pod_manifest(
        SandboxSpec(
            tls_sidecar_image=TLS_SIDECAR_IMAGE,
            execution_id="exec-1",
            image="img",
            node_pool="sandbox",
        )
    )["spec"]

    assert spec["nodeSelector"] == {NODE_POOL_LABEL: "sandbox"}
    assert spec["tolerations"] == [
        {"key": SANDBOX_TAINT_KEY, "operator": "Exists", "effect": "NoSchedule"}
    ]
    assert (
        "nodeSelector"
        not in build_pod_manifest(
            SandboxSpec(tls_sidecar_image=TLS_SIDECAR_IMAGE, execution_id="e", image="i")
        )["spec"]
    )


def test_the_node_pool_label_and_taint_match_the_eks_node_groups() -> None:
    nodes = (REPO_ROOT / "infra/terraform/eks-cluster/nodes.tf").read_text(encoding="utf-8")

    assert f'node_pool_label = "{NODE_POOL_LABEL}"' in nodes
    assert f'key = "{SANDBOX_TAINT_KEY}"' in nodes
    assert 'effect = "NO_SCHEDULE"' in nodes
