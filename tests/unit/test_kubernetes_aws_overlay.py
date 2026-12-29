"""The AWS overlay mounts the EKS workload secrets from Secrets Manager, never a Secret."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from scripts.eks_render import TENANT_ONLY_SECRETS
from scripts.tenant_registry import DEFAULT_SECRETS
from scripts.tenant_render import tenant_root, worker_env
from services import process
from services.tenant_admin import model
from services.tenant_admin.aws import ROLE_SPECS

REPOSITORY = Path(__file__).resolve().parents[2]
OVERLAY = REPOSITORY / "deploy" / "kubernetes" / "aws"
ROOT = REPOSITORY / "infra" / "terraform" / "examples" / "private-bedrock"
EKS_WORKLOAD_FILES = (ROOT / "eks.tf", ROOT / "slack_poster.tf")
SERVICES = REPOSITORY / "infra" / "terraform" / "container-services" / "services.tf"
PLATFORM_WORKLOADS = ("activity-worker", "inbound-webhook", "mcp-gateway")
WORKLOADS = (*PLATFORM_WORKLOADS, "litellm", "slack-poster")
TENANT_WORKLOADS = ("activity-worker", "mcp-gateway")
TENANT_GENERATED_SECRETS = {"mcp_gateway_token"}
REGISTRY = "123456789012.dkr.ecr.us-east-1.amazonaws.com/agentic-platform/"

pytestmark = pytest.mark.skipif(shutil.which("kubectl") is None, reason="kubectl renders it")


@pytest.fixture(scope="module")
def documents() -> list[dict[str, Any]]:
    rendered = process.run(
        ["kubectl", "kustomize", "--load-restrictor", "LoadRestrictionsNone", str(OVERLAY)],
        timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [document for document in yaml.safe_load_all(rendered) if document]


def _named(documents: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    return next(d for d in documents if d["kind"] == kind and d["metadata"]["name"] == name)


def _pod(documents: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return _named(documents, "Deployment", name)["spec"]["template"]["spec"]


def _container(documents: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return next(c for c in _pod(documents, name)["containers"] if c["name"] == name)


def _terraform_secret_keys() -> dict[str, set[str]]:
    text = "\n".join(path.read_text(encoding="utf-8") for path in EKS_WORKLOAD_FILES)
    pattern = re.compile(r'service_account = "([a-z-]+)"\n.*?secrets\s+= \[(.*?)\]', re.DOTALL)
    return {
        account: set(re.findall(r'"([a-z_]+)"', secrets))
        for account, secrets in pattern.findall(text)
    }


def _provider_keys(documents: list[dict[str, Any]], name: str) -> set[str]:
    """Map each Secrets Manager name a SecretProviderClass mounts to its secret store key.

    The names follow <prefix>/<group>/<key>, and the database group drops the database_ prefix
    of its keys. The Temporal CA belongs to the control plane, not to the secret store.
    """
    provider = _named(documents, "SecretProviderClass", name)
    keys = set()
    for entry in yaml.safe_load(provider["spec"]["parameters"]["objects"]):
        _, group, suffix = entry["objectName"].split("/")
        if group != "temporal":
            keys.add(("database_" if group == "database" else "") + suffix.replace("-", "_"))
    return keys


def test_no_rendered_object_is_a_secret(documents) -> None:
    assert not [d["metadata"]["name"] for d in documents if d["kind"] == "Secret"]


def test_the_review_worker_mounts_only_the_secrets_its_tenant_review_role_reads(documents) -> None:
    volume = next(v for v in _pod(documents, "review-worker")["volumes"] if v["name"] == "secrets")

    assert _pod(documents, "review-worker")["serviceAccountName"] == "review-worker"
    assert ROLE_SPECS[model.REVIEW_ROLE].service_account == "review-worker"
    assert volume["csi"]["volumeAttributes"]["secretProviderClass"] == "review-worker"
    assert _provider_keys(documents, "review-worker") == {"review_signing_key"}
    assert "review_signing_key" not in _provider_keys(documents, "activity-worker")


def _tenant_worker_secret_keys() -> set[str]:
    """A tenant's default own secrets, since a tenant worker reads no platform secret."""
    return set(DEFAULT_SECRETS)


def test_every_workload_runs_as_the_service_account_its_pod_identity_binds(documents) -> None:
    terraform = _terraform_secret_keys()

    for name in WORKLOADS:
        assert _pod(documents, name)["serviceAccountName"] == name
        assert name in terraform or name in TENANT_WORKLOADS
        _named(documents, "ServiceAccount", name)
    assert ROLE_SPECS[model.WORKER_ROLE].service_account == "activity-worker"


def test_each_workload_mounts_the_secrets_its_role_may_read(documents) -> None:
    terraform = {**_terraform_secret_keys(), "activity-worker": _tenant_worker_secret_keys()}

    for name in WORKLOADS:
        volume = next(v for v in _pod(documents, name)["volumes"] if v["name"] == "secrets")
        assert volume["csi"]["driver"] == "secrets-store.csi.k8s.io"
        assert volume["csi"]["volumeAttributes"]["secretProviderClass"] == name
        if name == "mcp-gateway":
            readable = terraform["activity-worker"] | TENANT_GENERATED_SECRETS
            assert _provider_keys(documents, name) <= readable, name
        elif name == "activity-worker":
            expected = terraform[name] - set(TENANT_ONLY_SECRETS)
            assert _provider_keys(documents, name) == expected, name
        else:
            assert _provider_keys(documents, name) == terraform[name], name
        provider = _named(documents, "SecretProviderClass", name)
        assert provider["spec"]["provider"] == "aws"
        assert provider["spec"]["parameters"]["usePodIdentity"] == "true"


def test_no_container_reads_a_kubernetes_secret(documents) -> None:
    for name in WORKLOADS:
        container = _container(documents, name)
        assert not [e for e in container.get("env", []) if "secretKeyRef" in e.get("valueFrom", {})]
        assert not [e for e in container.get("envFrom", []) if "secretRef" in e]
    for name in PLATFORM_WORKLOADS:
        env = {e["name"]: e.get("value") for e in _container(documents, name)["env"]}
        assert env["PLATFORM_SECRETS_DIR"] == "/mnt/secrets"
        assert "command" not in _container(documents, name)


def test_litellm_takes_only_the_settings_it_names(documents) -> None:
    container = _container(documents, "litellm")

    assert not container.get("envFrom")
    assert "DATABASE_URL" not in {e["name"] for e in container["env"]}
    assert container["command"][:2] == ["/bin/sh", "-c"]


def test_litellm_calls_the_fips_bedrock_runtime_endpoint_when_fips_is_on(documents) -> None:
    container = _container(documents, "litellm")
    script = container["command"][2]
    env = {e["name"]: e for e in container["env"]}

    for fips, expected in (
        ("true", "https://bedrock-runtime-fips.us-east-1.amazonaws.com"),
        ("false", ""),
    ):
        result = process.run(
            [
                "/bin/sh",
                "-c",
                script.replace(
                    "exec docker/prod_entrypoint.sh",
                    'printf %s "${AWS_BEDROCK_RUNTIME_ENDPOINT:-}" #',
                ),
                "litellm",
            ],
            timeout=process.SHORT_COMMAND_TIMEOUT_SECONDS,
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin", "AWS_REGION": "us-east-1", "AWS_USE_FIPS_ENDPOINT": fips},
        )
        assert result.stdout == expected, result.stderr
    assert (
        env["AWS_USE_FIPS_ENDPOINT"]["valueFrom"]["configMapKeyRef"]["name"]
        == "agentic-platform-eks"
    )
    assert (
        "AWS_BEDROCK_RUNTIME_ENDPOINT"
        not in _named(documents, "ConfigMap", "agentic-platform-eks")["data"]
    )


def test_every_image_comes_from_ecr(documents) -> None:
    for name in WORKLOADS:
        pod = _pod(documents, name)
        for container in pod["containers"] + pod.get("initContainers", []):
            assert container["image"].startswith(REGISTRY), container["image"]
    settings = _named(documents, "ConfigMap", "agentic-platform-eks")["data"]
    for key in ("OPENHANDS_AGENT_SERVER_IMAGE", "GATE_ENGINE_BUILDER_IMAGE", "SEMGREP_IMAGE"):
        assert settings[key].startswith(REGISTRY)
    assert settings["SANDBOX_NODE_POOL"] == "sandbox"


def test_the_activity_worker_renders_remedies_for_a_deployed_operator(documents) -> None:
    sources = {
        ref["configMapRef"]["name"] for ref in _container(documents, "activity-worker")["envFrom"]
    }
    settings = _named(documents, "ConfigMap", "agentic-platform-eks")["data"]

    assert "agentic-platform-eks" in sources
    assert settings["DEPLOYMENT_POSTURE"] == "deployed"


def test_a_ticket_the_deployed_activity_worker_admits_runs_the_review_and_policy_stages(
    documents,
) -> None:
    sources = {
        ref["configMapRef"]["name"] for ref in _container(documents, "activity-worker")["envFrom"]
    }
    settings = _named(documents, "ConfigMap", "agentic-platform-eks")["data"]

    assert "agentic-platform-eks" in sources
    assert (settings["INTAKE_RUN_REVIEWS"], settings["INTAKE_RUN_POLICY"]) == ("true", "true")


def test_the_deployed_semgrep_scans_with_the_rules_baked_into_its_image(documents) -> None:
    settings = _named(documents, "ConfigMap", "agentic-platform-eks")["data"]

    assert settings["SEMGREP_CONFIG"] == "/opt/semgrep/rules"


def test_the_tenant_workspace_sits_where_repository_intelligence_reads_it(documents) -> None:
    tenants_path = re.search(r'tenants_path\s+= "([^"]+)"', SERVICES.read_text())
    assert tenants_path is not None
    shared_path = tenants_path.group(1)
    claim = _named(documents, "PersistentVolumeClaim", "workspaces")
    volume = _named(documents, "PersistentVolume", claim["spec"]["volumeName"])
    env = worker_env("adp")

    assert claim["spec"]["storageClassName"] == ""
    assert volume["spec"]["csi"]["driver"] == "efs.csi.aws.com"
    assert "iam" in volume["spec"]["mountOptions"] and "tls" in volume["spec"]["mountOptions"]
    assert tenant_root("adp") == f"{shared_path}/adp"
    assert env["REPOSITORY_ROOT"].startswith(f"{shared_path}/adp/")
    assert env["EXECUTION_WORKSPACE_ROOT"].startswith(f"{shared_path}/adp/")


def test_the_temporal_clients_carry_the_client_security_groups(documents) -> None:
    temporal = _named(documents, "SecurityGroupPolicy", "temporal-clients")["spec"]
    internal = _named(documents, "SecurityGroupPolicy", "internal-clients")["spec"]

    assert set(temporal["podSelector"]["matchExpressions"][0]["values"]) == {
        "activity-worker",
        "review-worker",
        "inbound-webhook",
        "deployment-validate",
        "coordination",
    }
    assert len(temporal["securityGroups"]["groupIds"]) == 3
    assert set(internal["podSelector"]["matchExpressions"][0]["values"]) == {
        "litellm",
        "mcp-gateway",
    }


def test_gate_pods_reach_only_dns_litellm_the_registry_and_the_pod_identity_agent(
    documents,
) -> None:
    egress = _named(documents, "NetworkPolicy", "gate-engine-egress")["spec"]["egress"]
    ports = sorted((port["protocol"], port["port"]) for rule in egress for port in rule["ports"])

    assert ports == [("TCP", 53), ("TCP", 80), ("TCP", 443), ("TCP", 4443), ("UDP", 53)]
    agent = next(rule for rule in egress if rule["ports"][0]["port"] == 80)
    assert agent["to"] == [{"ipBlock": {"cidr": "169.254.170.23/32"}}]
    registry = next(rule for rule in egress if rule["ports"][0]["port"] == 443)
    assert all("except" not in peer["ipBlock"] for peer in registry["to"])
    assert "0.0.0.0/0" not in {peer["ipBlock"]["cidr"] for peer in registry["to"]}


def test_the_add_ons_outside_kube_system_take_the_policies_strict_mode_needs(documents) -> None:
    dns = _named(documents, "NetworkPolicy", "coredns-baseline")
    efs = _named(documents, "NetworkPolicy", "efs-csi-baseline")

    assert (dns["metadata"]["namespace"], efs["metadata"]["namespace"]) == (
        "coredns",
        "aws-efs-csi-driver",
    )
    assert dns["spec"]["ingress"][0]["from"] == [
        {"namespaceSelector": {}},
        {"ipBlock": {"cidr": "10.0.0.0/16"}},
    ]
    assert {port["port"] for port in dns["spec"]["ingress"][0]["ports"]} == {53}
    assert "ingress" not in efs["spec"]
    assert not [d for d in documents if d["metadata"].get("namespace") == "kube-system"]
    assert not [d for d in documents if d["kind"] == "ClusterNetworkPolicy"]


def test_the_load_balancer_controller_webhook_admits_only_the_vpc(documents) -> None:
    baseline = _named(documents, "NetworkPolicy", "load-balancer-controller-baseline")

    assert baseline["metadata"]["namespace"] == "aws-load-balancer-controller"
    assert baseline["spec"]["ingress"] == [
        {
            "from": [{"ipBlock": {"cidr": "10.0.0.0/16"}}],
            "ports": [{"protocol": "TCP", "port": 9443}],
        }
    ]
